import json
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent_search_gateway.config import AgentCredential
from agent_search_gateway.config.declarations import ProviderDeclaration, parse_declarations
from agent_search_gateway.config.loader import load_toml
from agent_search_gateway.config.references import resolve_fetch_order
from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.contracts.execution import AgentInvocation, LLMInvocation
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.instance_config import (
    EXAMPLE_ENV,
    PROCESSOR_TOML,
    PUBLIC_POOL_TOML,
    connect,
    declare,
    unused_web,
)


def test_public_loader_accepts_only_explicit_instance_arrays() -> None:
    fixtures = Path(__file__).parents[1] / "fixtures" / "instance_config"
    legacy, unified = fixtures / "legacy.toml", fixtures / "unified.toml"
    before = legacy.read_bytes(), unified.read_bytes()
    catalog = builtin_definitions()
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(load_toml(legacy), catalog, EXAMPLE_ENV)
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    for hint in (
        "[[providers.tavily.search]]",
        "[[providers.tavily.instances]]",
        'endpoint = "search"',
        "name",
        "interface",
    ):
        assert hint in caught.value.message

    config = resolve_config(load_toml(unified), catalog, EXAMPLE_ENV)
    expected = json.loads((fixtures / "expected.json").read_text(encoding="utf-8"))
    assert [
        [
            i.key.provider,
            i.order,
            i.key.instance,
            i.interface,
            i.enabled,
            i.protocol,
            i.endpoint,
            i.model,
            i.defaults,
        ]
        for p in config.providers
        for i in p.instances
    ] == expected["rows"]
    assert (legacy.read_bytes(), unified.read_bytes()) == before


def test_legacy_native_array_wins_over_incomplete_new_row(caplog: pytest.LogCaptureFixture) -> None:
    data = tomllib.loads("""
        [[providers.linkup.search]]
        PRIVATE_OPTION = "PRIVATE_VALUE"

        [[providers.linkup.instances]]
        endpoint = "fetch"
        interface = "fetch"
    """)
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, builtin_definitions())
    error = caught.value
    assert error.code == ErrorCode.CONFIG_ERROR
    assert "providers.linkup.search" in error.message
    assert "[[providers.linkup.instances]]" in error.message
    assert 'endpoint = "search"' in error.message
    assert "name" in error.message and "interface" in error.message
    assert "PRIVATE" not in repr(error) + error.message + caplog.text
    assert error.__cause__ is error.__context__ is None


@pytest.mark.parametrize(
    ("source", "path", "target", "hint"),
    [
        (
            "[[providers.doubao.fetch]]",
            "[[providers.doubao.fetch]]",
            "doubao",
            'endpoint = "fetch"',
        ),
        ("[providers.doubao.fetch]", "providers.doubao.fetch", "doubao", 'interface = "fetch"'),
        ("[providers.arxiv.academic]", "providers.arxiv.academic", "arxiv", 'endpoint = "query"'),
        ("[providers.linkup.search]", "providers.linkup.search", "linkup", "array"),
        (
            "[providers.firecrawl]\nsearch_limit=2",
            "providers.firecrawl.search_limit",
            "firecrawl",
            "instances[].extra_body.limit",
        ),
        ("[oa_resolvers]", "oa_resolvers", "unpaywall", 'endpoint = "doi"'),
        ("[web_providers]", "web_providers", "<name>", "fetch.order"),
        ("[academic_providers]", "academic_providers", "<name>", "academic"),
    ],
)
def test_native_migration_targets_explicit_instances(
    source: str, path: str, target: str, hint: str
) -> None:
    data = tomllib.loads("[[providers.antigravity.instances]]\n" + source)
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, builtin_definitions())
    message = caught.value.message
    assert path in message and hint in message
    assert f"[[providers.{target}.instances]]" in message
    if source == "[providers.doubao.fetch]":
        assert "[[providers.doubao.fetch]]" not in message


@pytest.mark.parametrize("field", ["PRIVATE_OPTION", "extract"])
def test_unregistered_arrays_are_not_treated_as_legacy_endpoints(
    field: str, caplog: pytest.LogCaptureFixture
) -> None:
    data = tomllib.loads(f'[[providers.linkup.{field}]]\nvalue = "PRIVATE_VALUE"')
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, builtin_definitions())
    error = caught.value
    assert error.code == ErrorCode.CONFIG_ERROR
    assert "providers.linkup" in error.message
    assert "removed" not in error.message and "endpoint =" not in error.message
    assert field not in error.message
    assert "PRIVATE" not in repr(error) + error.message + caplog.text
    assert error.__cause__ is error.__context__ is None


@pytest.mark.parametrize(
    ("source", "path", "target"),
    [
        ("[providers.linkup]", "linkup.api_url", "providers.linkup.credentials[].api_url"),
        (
            "[[providers.linkup.instances]]",
            "linkup.instances[0].max_concurrency",
            "providers.linkup.credentials[].max_concurrency",
        ),
        (
            '[providers.primary]\ntype = "llm"',
            "primary.api_key_env",
            "providers.primary.credentials[].api_key_env",
        ),
        (
            '[providers.primary]\ntype = "llm"\n[[providers.primary.instances]]',
            "primary.instances[0].api_url",
            "providers.primary.credentials[].api_url",
        ),
        (
            '[providers.primary]\ntype = "llm"\n[[providers.primary.instances]]',
            "primary.instances[0].use_proxy",
            "belongs in providers.primary",
        ),
        (
            "[[providers.linkup.credentials]]",
            "linkup.credentials[0].credential_strategy",
            "belongs in providers.linkup",
        ),
    ],
)
def test_misplaced_option_reports_its_owner_without_the_value(
    source: str, path: str, target: str
) -> None:
    field = path.rsplit(".", 1)[-1]
    data = tomllib.loads(f'{source}\n{field} = "PRIVATE"')
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, builtin_definitions())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"providers.{path}" in caught.value.message
    assert target in caught.value.message
    assert "PRIVATE" not in caught.value.message


@pytest.mark.parametrize("name", ["linkup", "antigravity"])
def test_provider_kinds_are_known_before_legacy_checks(name: str) -> None:
    data = tomllib.loads(f"""
        [[providers.tavily.search]]
        [providers.{name}]
        type = "llm"
    """)
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, builtin_definitions())
    assert f"providers.{name} is reserved" in caught.value.message


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            "[[providers.linkup.instances]]\nextra_body.search.PRIVATE = true",
            "providers.linkup.instances[0].extra_body.search",
        ),
        (
            '[providers.local]\ntype = "llm"\n'
            '[[providers.local.instances]]\napi_endpoint = "PRIVATE"',
            "providers.local.instances[0].api_endpoint",
        ),
        (
            "[[providers.linkup.instances]]\nuse_proxy = true",
            "providers.linkup.instances[0].use_proxy",
        ),
    ],
)
def test_removed_row_fields_precede_other_incomplete_rows(source: str, expected: str) -> None:
    data = tomllib.loads("[[providers.antigravity.instances]]\n" + source)
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, builtin_definitions())
    assert expected in caught.value.message
    assert "PRIVATE" not in caught.value.message


def test_known_migrations_precede_unknown_provider_options() -> None:
    data = tomllib.loads("""
        [[providers.linkup.PRIVATE]]
        [[providers.tavily.search]]
    """)
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, builtin_definitions())
    assert "[[providers.tavily.instances]]" in caught.value.message
    assert "PRIVATE" not in caught.value.message


def test_explicit_disabled_row_reserves_its_name() -> None:
    data = tomllib.loads("""
        [[providers.linkup.instances]]
        name = "shared"
        interface = "web"
        endpoint = "search"
        enabled = false

        [[providers.linkup.instances]]
        name = "shared"
        interface = "fetch"
        endpoint = "fetch"
    """)
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, builtin_definitions())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert "providers.linkup.instances[0]" in caught.value.message
    assert "providers.linkup.instances[1]" in caught.value.message


def test_explicit_name_is_case_sensitive_and_not_trimmed() -> None:
    data = tomllib.loads("""
        [[providers.linkup.instances]]
        name = "Page"
        interface = "fetch"
        endpoint = "fetch"

        [[providers.linkup.instances]]
        name = "page"
        interface = "fetch"
        endpoint = "fetch"

        [[providers.linkup.instances]]
        name = " page "
        interface = "fetch"
        endpoint = "fetch"
    """)
    (provider,) = parse_declarations(data, builtin_definitions())
    assert [(row.key.instance, row.order) for row in provider.instances] == [
        ("Page", 0),
        ("page", 1),
        (" page ", 2),
    ]


def test_explicit_name_is_scoped_to_provider() -> None:
    data = tomllib.loads("""
        [[providers.linkup.instances]]
        name = "page"
        interface = "fetch"
        endpoint = "fetch"

        [[providers.antigravity.instances]]
        name = "page"
        interface = "fetch"
    """)
    providers = parse_declarations(data, builtin_definitions())
    assert [(row.key, row.order) for p in providers for row in p.instances] == [
        (InstanceKey("linkup", "page"), 0),
        (InstanceKey("antigravity", "page"), 0),
    ]


def test_instances_requires_an_array_of_tables() -> None:
    data = tomllib.loads("[providers.linkup.instances]")
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, builtin_definitions())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert "[[providers.linkup.instances]]" in caught.value.message


def test_instances_reports_non_table_index() -> None:
    data = tomllib.loads("""
        [providers.linkup]
        instances = [{ name = "page", interface = "fetch", endpoint = "fetch" }, "PRIVATE"]
    """)
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, builtin_definitions())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert "providers.linkup.instances[1] must be a table" in caught.value.message
    assert "PRIVATE" not in caught.value.message


_INSTANCE_CASES = pytest.mark.parametrize(
    ("name", "settings", "fields"),
    [
        ("linkup", {}, {"endpoint": "fetch"}),
        (
            "local",
            {"type": "llm"},
            {"protocol": "openai", "endpoint": "responses", "model": "m"},
        ),
        ("antigravity", {}, {}),
    ],
)


@_INSTANCE_CASES
@pytest.mark.parametrize("enabled", [1, "false"], ids=["number", "string"])
def test_explicit_switch_rejects_non_booleans(
    name: str, settings: dict[str, object], fields: dict[str, object], enabled: object
) -> None:
    row = {**fields, "name": "page", "interface": "fetch", "enabled": enabled}
    table = {**settings, "instances": [row]}
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations({"providers": {name: table}}, builtin_definitions())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"providers.{name}.instances[0].enabled must be a boolean" in caught.value.message


@_INSTANCE_CASES
def test_only_omitted_switch_defaults_to_enabled(
    name: str, settings: dict[str, object], fields: dict[str, object]
) -> None:
    base = {**fields, "interface": "fetch"}
    rows = [
        {**base, "name": "omitted"},
        {**base, "name": "off", "enabled": False},
        {**base, "name": "on", "enabled": True},
    ]
    data = {"providers": {name: {**settings, "instances": rows}}}
    (provider,) = parse_declarations(data, builtin_definitions())
    assert [(row.key.instance, row.enabled) for row in provider.instances] == [
        ("omitted", True),
        ("off", False),
        ("on", True),
    ]
    assert "enabled" not in rows[0]


@_INSTANCE_CASES
@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("invalid", [None, "  ", 7], ids=["missing", "blank", "number"])
@pytest.mark.parametrize("field", ["name", "interface"])
def test_explicit_identity_and_interface_are_required_even_when_disabled(
    name: str,
    settings: dict[str, object],
    fields: dict[str, object],
    enabled: bool,
    invalid: object,
    field: str,
) -> None:
    row = {**fields, "name": "page", "interface": "fetch", "enabled": enabled}
    if invalid is None:
        del row[field]
    else:
        row[field] = invalid
    table = {**settings, "instances": [row]}
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations({"providers": {name: table}}, builtin_definitions())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"providers.{name}.instances[0].{field}" in caught.value.message


@pytest.mark.parametrize("field", ["name", "interface", "endpoint"])
def test_misplaced_instance_fields_report_known_paths_without_values(field: str) -> None:
    with pytest.raises(ConfigFailure) as caught:
        declare({"providers": {"antigravity": {field: "PRIVATE"}}})
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"providers.antigravity.{field}" in caught.value.message
    assert "PRIVATE" not in caught.value.message


def test_linkup_instances_keep_interleaved_declaration_order() -> None:
    data = tomllib.loads("""
        [[providers.linkup.instances]]
        name = "standard"
        interface = "web"
        endpoint = "search"
        extra_body = { depth = "standard", includeDomains = ["example.org"] }

        [[providers.linkup.instances]]
        name = "page"
        interface = "fetch"
        endpoint = "fetch"

        [[providers.linkup.instances]]
        name = "deep"
        interface = "web"
        endpoint = "search"
        extra_body = { depth = "deep" }
    """)
    catalog = builtin_definitions()
    (provider,) = parse_declarations(data, catalog)
    assert isinstance(provider, ProviderDeclaration)
    assert [(i.key.instance, i.endpoint, i.interface, i.order) for i in provider.instances] == [
        ("standard", "search", "web", 0),
        ("page", "fetch", "fetch", 1),
        ("deep", "search", "web", 2),
    ]
    standard, page, deep = provider.instances
    endpoints = catalog["linkup"].endpoints
    assert standard.binding is deep.binding is endpoints["search"].bindings["web"]
    assert page.binding is endpoints["fetch"].bindings["fetch"]
    assert standard.policy is deep.policy is endpoints["search"].bindings["web"].policy
    assert page.policy is endpoints["fetch"].bindings["fetch"].policy
    data["providers"]["linkup"]["instances"][0]["extra_body"]["includeDomains"].clear()
    deep.defaults.clear()
    assert standard.defaults == {"depth": "standard", "includeDomains": ["example.org"]}
    assert page.defaults == {}
    assert deep.defaults == {"depth": "deep"}


@pytest.mark.parametrize(
    ("fields", "field"),
    [
        pytest.param({}, "endpoint", id="missing"),
        pytest.param({"endpoint": " "}, "endpoint", id="blank"),
        pytest.param({"endpoint": 1}, "endpoint", id="number"),
        pytest.param({"endpoint": "PRIVATE"}, "endpoint", id="unknown"),
        pytest.param({"endpoint": "fetch"}, "interface", id="wrong-interface"),
        pytest.param({"endpoint": "search", "model": "PRIVATE"}, "model", id="model"),
        pytest.param({"endpoint": "search", "protocol": "PRIVATE"}, "protocol", id="protocol"),
        pytest.param(
            {"endpoint": "search", "extra_body": {"q": "PRIVATE"}},
            "extra_body",
            id="protected",
        ),
        pytest.param(
            {"endpoint": "search", "extra_body": {"depth": "PRIVATE"}},
            "extra_body",
            id="invalid-depth",
        ),
    ],
)
def test_disabled_native_row_validates_explicit_fields(
    fields: dict[str, object], field: str
) -> None:
    row = {"name": "test", "interface": "web", "enabled": False, **fields}
    data = {"providers": {"linkup": {"instances": [row]}}}
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, builtin_definitions())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"providers.linkup.instances[0].{field}" in caught.value.message
    assert "PRIVATE" not in caught.value.message


def test_linkup_fetch_does_not_require_search_depth() -> None:
    row = {"name": "page", "interface": "fetch", "endpoint": "fetch"}
    data = {"providers": {"linkup": {"instances": [row]}}}
    (provider,) = parse_declarations(data, builtin_definitions())
    assert isinstance(provider, ProviderDeclaration)
    (page,) = provider.instances
    assert page.enabled and page.defaults == {}
    assert page.policy is not None and page.policy.missing_default({}) is None


def test_explicit_native_row_respects_injected_binding_without_policy() -> None:
    tavily = builtin_definitions()["tavily"]
    search = tavily.endpoints["search"]
    binding = replace(search.bindings["web"], policy=None)
    endpoint = replace(search, bindings={"web": binding})
    catalog = {"tavily": replace(tavily, endpoints={"search": endpoint})}
    row: dict[str, object] = {"name": "links", "interface": "web", "endpoint": "search"}
    data = {"providers": {"tavily": {"instances": [row]}}}
    (provider,) = parse_declarations(data, catalog)
    assert isinstance(provider, ProviderDeclaration)
    assert provider.instances[0].binding is binding
    row["extra_body"] = {}
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, catalog)
    assert "providers.tavily.instances[0].extra_body" in caught.value.message


@pytest.mark.parametrize("second", [{}, {"interface": "academic"}, {"name": "search"}])
def test_native_declaration_explicit_name_collisions(second: dict[str, object]) -> None:
    with pytest.raises(ConfigFailure) as caught:
        row = {"name": "search", "interface": "web", "endpoint": "search"}
        declare({"providers": {"valyu": {"instances": [row, {**row, **second, "enabled": False}]}}})
    assert "providers.valyu.instances[0]" in str(caught.value)
    assert "providers.valyu.instances[1]" in str(caught.value)


def test_native_declaration_keeps_exact_names_endpoint_order_and_binding() -> None:

    valyu, tavily = declare(
        tomllib.loads("""
        [[providers.valyu.instances]]
        name = "contents"
        interface = "fetch"
        endpoint = "contents"
        enabled = false
        [[providers.valyu.credentials]]
        api_key_env = "UNSET"
        [[providers.valyu.instances]]
        interface = "web"
        endpoint = "search"
        enabled = false
        name = "Fast:/a.b"
        [[providers.valyu.instances]]
        endpoint = "search"
        name = "fast:/a.b"
        interface = "academic"
        enabled = true
        [[providers.tavily.instances]]
        interface = "fetch"
        endpoint = "extract"
        enabled = false
        name = "fast:/a.b"
    """)
    )
    assert [i.key for i in valyu.instances] == [
        InstanceKey("valyu", "contents"),
        InstanceKey("valyu", "Fast:/a.b"),
        InstanceKey("valyu", "fast:/a.b"),
    ]
    assert [(i.order, i.interface, i.enabled) for i in valyu.instances] == [
        (0, "fetch", False),
        (1, "web", False),
        (2, "academic", True),
    ]
    last = valyu.instances[-1]
    expected = builtin_definitions()["valyu"].endpoints["search"].bindings["academic"]
    assert last.binding is expected
    assert last.policy is expected.policy
    assert last.endpoint == "search"
    assert last.path == "providers.valyu.instances[2]"
    assert last.model is None
    assert tavily.instances[0].key == InstanceKey("tavily", "fast:/a.b")
    assert valyu.active and not tavily.active


@pytest.mark.parametrize(
    ("data", "path", "hint"),
    [
        ("[web_providers]", "web_providers", "providers"),
        ("[providers]\ndefault_max_concurrency=2", "default_max_concurrency", "credentials"),
        ("[providers.tavily]\napi_key='private_key'", "providers.tavily.api_key", "api_key_env"),
        ("[providers.tavily]\nsearch.enabled=true", "providers.tavily.search", "array"),
        ("[providers.tavily]\nweb.enabled=false", "providers.tavily.web", "search"),
        ("[providers.doubao.fetch]", "providers.doubao.fetch", "[[providers.doubao.instances]]"),
        ("[providers.arxiv.academic]", "providers.arxiv.academic", "query"),
        ("[providers.unpaywall.resolve]", "providers.unpaywall.resolve", "doi"),
        ("[providers.tavily]\ntype='llm'", "providers.tavily", "reserved"),
        ("[providers.antigravity]\ntype='llm'", "providers.antigravity", "reserved"),
        ("[[providers.tavily.private_unknown]]", "providers.tavily", "unknown config key"),
        ("[providers.tavily]\ninstances=[false]", "providers.tavily.instances[0]", "table"),
        ("[providers.tavily]\napi_url='private_url'", "providers.tavily.api_url", "credentials"),
        ("[providers.firecrawl]\nsearch_limit=2", "search_limit", "instances[].extra_body.limit"),
    ],
)
def test_native_declaration_safe_migration(data: str, path: str, hint: str) -> None:
    with pytest.raises(ConfigFailure) as caught:
        declare(tomllib.loads(data))
    message = str(caught.value)
    assert path in message and hint in message
    assert "private" not in message


def test_native_declaration_duplicate_precedes_activation_requirements() -> None:
    with pytest.raises(ConfigFailure) as caught:
        declare(
            {
                "providers": {
                    "linkup": {
                        "instances": [
                            {
                                "name": "search",
                                "interface": "web",
                                "endpoint": "search",
                                "enabled": True,
                            },
                            {
                                "name": "search",
                                "interface": "web",
                                "endpoint": "search",
                                "enabled": False,
                            },
                        ]
                    }
                }
            }
        )
    assert "providers.linkup.instances[0]" in str(caught.value)
    assert "providers.linkup.instances[1]" in str(caught.value)


def test_native_declaration_uses_only_the_injected_catalog() -> None:
    from agent_search_gateway.config.declarations import parse_declarations
    from agent_search_gateway.providers.native.registry import builtin_definitions

    data: dict[str, object] = {
        "providers": {
            "tavily": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": False}
                ]
            }
        }
    }
    with pytest.raises(ConfigFailure):
        parse_declarations(data, {})
    tavily = builtin_definitions()["tavily"]
    search = tavily.endpoints["search"]
    binding = replace(search.bindings["web"], policy=None)
    endpoint = replace(search, bindings={"web": binding})
    catalog = {"tavily": replace(tavily, endpoints={"search": endpoint})}
    (provider,) = parse_declarations(data, catalog)
    assert provider.instances[0].binding is binding
    with pytest.raises(ConfigFailure, match="extra_body"):
        parse_declarations(
            {
                "providers": {
                    "tavily": {
                        "instances": [
                            {
                                "name": "search",
                                "interface": "web",
                                "endpoint": "search",
                                "enabled": False,
                                "extra_body": {},
                            }
                        ]
                    }
                }
            },
            catalog,
        )


def test_native_declaration_endpoint_named_fetch_is_valid() -> None:
    (doubao,) = declare(
        tomllib.loads(
            "[[providers.doubao.instances]]\nname = 'fetch'\n"
            "interface = 'fetch'\nendpoint = 'fetch'\nenabled = true"
        )
    )
    assert doubao.instances[0].interface == "fetch"


def _resolve(data: dict[str, object], environ: Mapping[str, str] | None = None) -> ResolvedConfig:
    return resolve_config(
        data, builtin_definitions(), {"KEY_C": "synthetic"} if environ is None else environ
    )


def _llm(**settings: object) -> dict[str, object]:
    return {
        "type": "llm",
        "credentials": [{"api_url": "https://test.example", "api_key_env": "KEY_C"}],
        **settings,
    }


def _with_common_pool(name: str, table: Mapping[str, object]) -> dict[str, object]:
    return {
        "providers": {
            name: table,
            "common": _llm(
                instances=[
                    {
                        "name": "processing",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "interface": "processing",
                        "enabled": True,
                        "model": "base",
                    }
                ],
            ),
        },
        "fetch_llm": {"providers": [{"provider": "common", "instance": "processing"}]},
    }


def test_disabled_explicit_name_collides_across_endpoints(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    original = b"""
        [[providers.tavily.instances]]
        name = "search"
        interface = "web"
        endpoint = "search"
        enabled = true
        [[providers.tavily.instances]]
        interface = "fetch"
        endpoint = "extract"
        enabled = false
        name = "search"
    """
    config.write_bytes(original)
    with pytest.raises(ConfigFailure) as caught:
        declare(tomllib.loads(config.read_text()))
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert "providers.tavily.instances[0]" in str(caught.value)
    assert "providers.tavily.instances[1]" in str(caught.value)
    assert config.read_bytes() == original


def test_valyu_defaults_are_owned_by_each_enabled_interface() -> None:
    data = tomllib.loads("""
        [providers.valyu]
        credential_strategy = "fill_first"
        [[providers.valyu.credentials]]
        api_url = "https://api.valyu.ai"
        api_key_env = "KEY_C"
        [[providers.valyu.instances]]
        interface = "web"
        endpoint = "search"
        name = "general"
        enabled = true
        extra_body.max_num_results = 5
        [[providers.valyu.instances]]
        endpoint = "search"
        name = "papers"
        interface = "academic"
        enabled = true
        extra_body.max_num_results = 10
        [[providers.valyu.instances]]
        name = "contents"
        interface = "fetch"
        endpoint = "contents"
        enabled = true
        extra_body.extract_effort = "normal"
    """)
    for enabled in (True, False):
        data["providers"]["valyu"]["instances"][1]["enabled"] = enabled
        result = _resolve(_with_common_pool("valyu", data["providers"]["valyu"]))
        valyu = result.providers[0]
        assert valyu.name == "valyu"
        assert valyu.credential_strategy == "fill_first"
        expected = ("web", "academic", "fetch") if enabled else ("web", "fetch")
        assert tuple(i.interface for i in valyu.instances if i.enabled) == expected
        web, academic, fetch = valyu.instances
        assert web.defaults == {"max_num_results": 5}
        assert academic.defaults == {"max_num_results": 10}
        assert fetch.defaults == {"extract_effort": "normal"}
        web.defaults.clear()
        assert web.defaults == {"max_num_results": 5}


@pytest.mark.parametrize(
    "table",
    [
        {},
        {"instances": []},
        {
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": False}
            ]
        },
    ],
)
def test_omitted_or_disabled_interface_is_inactive(table: dict[str, object]) -> None:
    (provider,) = declare({"providers": {"linkup": table}})
    assert not provider.active
    assert not any(item.enabled for item in provider.instances)


@pytest.mark.parametrize(
    ("table", "field"),
    [
        ({"search": "PRIVATE"}, "search"),
        (
            {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": 1}
                ]
            },
            "instances[0].enabled",
        ),
        (
            {
                "instances": [
                    {
                        "name": "search",
                        "endpoint": "search",
                        "interface": "resolve",
                        "enabled": True,
                    }
                ]
            },
            "instances[0].interface",
        ),
        ({"alias": "PRIVATE"}, "alias"),
        ({"search": {}}, "search"),
        (
            {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": False,
                        "search": {},
                    }
                ]
            },
            "instances[0].search",
        ),
        (
            {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": False,
                        "extra_body": {"search": {"custom": "PRIVATE"}},
                    }
                ]
            },
            "instances[0].extra_body.search",
        ),
        (
            {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": False,
                        "model": "PRIVATE",
                    }
                ]
            },
            "instances[0].model",
        ),
        (
            {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": False,
                        "credentials": [],
                    }
                ]
            },
            "instances[0].credentials",
        ),
        (
            {
                "instances": [
                    {
                        "name": "contents",
                        "interface": "fetch",
                        "endpoint": "contents",
                        "enabled": False,
                        "max_concurrency": 1,
                    }
                ]
            },
            "instances[0].max_concurrency",
        ),
        (
            {
                "instances": [
                    {
                        "name": "search",
                        "endpoint": "search",
                        "enabled": False,
                        "interface": "academic",
                        "rate_limits": [],
                    }
                ]
            },
            "instances[0].rate_limits",
        ),
        (
            {
                "instances": [
                    {
                        "name": "search",
                        "endpoint": "search",
                        "enabled": False,
                        "interface": "academic",
                        "min_interval_seconds": 1,
                    }
                ]
            },
            "instances[0].min_interval_seconds",
        ),
        (
            {
                "instances": [
                    {
                        "name": "search",
                        "endpoint": "search",
                        "enabled": False,
                        "interface": "academic",
                        "extra_body": {"query": "PRIVATE"},
                    }
                ]
            },
            "instances[0].extra_body",
        ),
        (
            {
                "instances": [
                    {
                        "name": "contents",
                        "interface": "fetch",
                        "endpoint": "contents",
                        "enabled": False,
                        "extra_body": {"urls": "PRIVATE"},
                    }
                ]
            },
            "instances[0].extra_body",
        ),
        (
            {
                "instances": [
                    {
                        "name": "search",
                        "interface": "web",
                        "endpoint": "search",
                        "enabled": False,
                        "extra_body": "PRIVATE",
                    }
                ]
            },
            "instances[0].extra_body",
        ),
        ({"use_proxy": 1}, "use_proxy"),
        ({"credential_strategy": "PRIVATE"}, "credential_strategy"),
    ],
)
def test_invalid_declaration_identifies_field_without_value(
    table: dict[str, object], field: str
) -> None:
    with pytest.raises(ConfigFailure) as failure:
        connect({"providers": {"valyu": table}}, {})
    assert failure.value.code == ErrorCode.CONFIG_ERROR
    assert f"providers.valyu.{field}" in failure.value.message
    assert "PRIVATE" not in failure.value.message


@pytest.mark.parametrize(
    ("name", "interface", "field", "valid", "invalid"),
    [
        ("linkup", "web", "depth", "standard", "PRIVATE"),
        ("alphaxiv", "academic", "difficulty", 3, 0),
    ],
)
def test_required_defaults_apply_only_when_enabled(
    name: str, interface: str, field: str, valid: object, invalid: object
) -> None:
    endpoint = "search" if name == "linkup" else "discover_papers"
    entry: dict[str, object] = {
        "name": endpoint,
        "endpoint": endpoint,
        "interface": interface,
        "enabled": True,
    }
    table: dict[str, object] = {
        "credentials": [{"api_url": "https://test.example", "api_key_env": "KEY_C"}],
        "instances": [entry],
    }
    data = _with_common_pool(name, table)
    path = f"providers.{name}.instances[0].extra_body"
    with pytest.raises(ConfigFailure) as failure:
        _resolve(data)
    assert f"{path}.{field}" in failure.value.message

    entry["extra_body"] = {field: valid}
    provider = _resolve(data).providers[0]
    assert [(i.endpoint, i.interface) for i in provider.instances if i.enabled] == [
        (endpoint, interface)
    ]

    entry.update(enabled=False, extra_body={field: invalid})
    with pytest.raises(ConfigFailure) as failure:
        _resolve(data)
    assert path in failure.value.message
    assert "PRIVATE" not in failure.value.message


@pytest.mark.parametrize(
    ("order", "path"),
    [
        ("valyu", "fetch.order"),
        ([True], "fetch.order[0]"),
        (["valyu", "valyu"], "fetch.order[0]"),
        ([{"provider": "valyu"}, {"provider": "valyu"}], "fetch.order[1]"),
        ([{"provider": "PRIVATE"}], "fetch.order[0].provider"),
        ([{"provider": "brave"}], "fetch.order[0].provider"),
        ([{"provider": "unpaywall"}], "fetch.order[0].provider"),
        (["PRIVATE"], "fetch.order[0]"),
        (["brave"], "fetch.order[0]"),
        (["unpaywall"], "fetch.order[0]"),
    ],
)
def test_invalid_fetch_preference_points_to_item(order: object, path: str) -> None:
    with pytest.raises(ConfigFailure) as failure:
        resolve_fetch_order({"fetch": {"order": order}}, (), builtin_definitions())
    assert path in failure.value.message
    assert "PRIVATE" not in failure.value.message


def test_fetch_order_prioritizes_enabled_names_then_follows_declarations() -> None:
    data = tomllib.loads("""
        [providers.valyu]
        credentials = [{api_url = "https://api.valyu.ai", api_key_env = "KEY_C"}]
        [[providers.valyu.instances]]
        name = "contents"
        interface = "fetch"
        endpoint = "contents"
        enabled = true
        [providers.local]
        type = "llm"
        credentials = [{api_url = "https://test.example", api_key_env = "KEY_C"}]
        [[providers.local.instances]]
        name = "fetch"
        protocol = "openai"
        endpoint = "responses"
        interface = "fetch"
        enabled = true
        model = "example-model"
        [[providers.local.instances]]
        name = "processing"
        protocol = "openai"
        endpoint = "responses"
        interface = "processing"
        enabled = true
        model = "example-model"
        [providers.tavily]
        [[providers.tavily.instances]]
        name = "extract"
        interface = "fetch"
        endpoint = "extract"
        enabled = false
        [[providers.antigravity.credentials]]
        command = "agy"
        [[providers.antigravity.instances]]
        name = "fetch"
        interface = "fetch"
        enabled = true
        [providers.deepseek]
        credentials = [{api_url = "https://test.example", api_key_env = "KEY_C"}]
        [[providers.deepseek.instances]]
        name = "fetch"
        interface = "fetch"
        endpoint = "fetch"
        enabled = true
        [fetch]
        order = [
            {provider = "antigravity"}, {provider = "tavily"},
            {provider = "exa"}, {provider = "local"},
        ]
        [fetch_llm]
        providers = [{provider = "local", instance = "processing"}]
    """)
    result = _resolve(data)
    assert [p.name for p in result.providers] == list(data["providers"])
    agent = InstanceKey("antigravity", "fetch")
    local = InstanceKey("local", "fetch")
    valyu = InstanceKey("valyu", "contents")
    deepseek = InstanceKey("deepseek", "fetch")
    assert result.fetch_order == (agent, local, valyu, deepseek)
    data.pop("fetch")
    assert _resolve(data).fetch_order == (valyu, local, agent, deepseek)


@pytest.mark.parametrize(
    "providers",
    [
        {"valyu": _llm()},
        {"antigravity": _llm()},
        {"unknown": {}},
        {"unknown": {"type": "agent"}},
        {"a:b": _llm()},
        {" ": _llm()},
    ],
)
def test_custom_names_must_not_shadow_or_alias_builtin_providers(
    providers: dict[str, object],
) -> None:
    name, table = next(iter(providers.items()))
    assert isinstance(table, dict)
    with pytest.raises(ConfigFailure):
        _resolve(_with_common_pool(name, table))
    with pytest.raises(ConfigFailure):
        declare({"providers": providers})


@pytest.mark.parametrize("agent", [True, False])
def test_generated_explicit_name_collision_includes_disabled_and_precedes_model(
    agent: bool,
) -> None:
    name = "antigravity" if agent else "primary"
    table = {} if agent else _llm()
    row = {"name": "web", "interface": "web"}
    if not agent:
        row.update(protocol="anthropic", endpoint="messages")
    table["instances"] = [row, {**row, "enabled": False}]
    with pytest.raises(ConfigFailure) as caught:
        declare({"providers": {name: table}})
    for index in (0, 1):
        assert f"providers.{name}.instances[{index}]" in str(caught.value)


@pytest.mark.parametrize("agent", [True, False])
@pytest.mark.parametrize("field", ["web", "academic", "fetch", "resolve"])
def test_generated_legacy_tables_point_to_instance_arrays(agent: bool, field: str) -> None:
    name = "antigravity" if agent else "primary"
    table = {} if agent else _llm()
    table[field] = {"enabled": False}
    with pytest.raises(ConfigFailure) as caught:
        declare({"providers": {name: table}})
    assert f"providers.{name}.{field}" in str(caught.value)
    assert f"[[providers.{name}.instances]]" in str(caught.value)


@pytest.mark.parametrize("interface", ["web", "academic", "fetch", "processing"])
def test_llm_activation_requires_its_own_model_and_budget(interface: str) -> None:
    row: dict[str, object] = {
        "name": "worker",
        "interface": interface,
        "enabled": False,
        "protocol": "anthropic",
        "endpoint": "messages",
    }
    table = _llm(instances=[row])
    data = {"providers": {"primary": table}}
    (disabled,) = declare(data)
    assert not disabled.active and disabled.instances[0].invocation is None
    row["enabled"] = True
    with pytest.raises(ConfigFailure) as caught:
        declare(data)
    assert "providers.primary.instances[0].model" in str(caught.value)
    row["model"] = "same"
    with pytest.raises(ConfigFailure) as caught:
        declare(data)
    assert "providers.primary.instances[0].extra_body.max_tokens" in str(caught.value)
    row["extra_body"] = {"max_tokens": 1}
    (enabled,) = declare(data)
    assert enabled.instances[0].invocation == LLMInvocation("primary", "same", {"max_tokens": 1})


@pytest.mark.parametrize(
    ("fields", "path"),
    [
        ({"instances": {}}, "instances"),
        ({"instances": [False]}, "instances[0]"),
        (
            {
                "instances": [
                    {
                        "name": "web",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "enabled": False,
                        "interface": "resolve",
                    }
                ]
            },
            "instances[0].interface",
        ),
        (
            {
                "instances": [
                    {
                        "name": "web",
                        "interface": "web",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "enabled": False,
                        "model": " ",
                    }
                ]
            },
            "instances[0].model",
        ),
        (
            {
                "instances": [
                    {
                        "name": "web",
                        "interface": "web",
                        "endpoint": "responses",
                        "enabled": False,
                        "protocol": "private",
                    }
                ]
            },
            "instances[0].protocol",
        ),
        (
            {
                "instances": [
                    {
                        "name": "web",
                        "interface": "web",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "enabled": False,
                        "credentials": [],
                    }
                ]
            },
            "instances[0].credentials",
        ),
        (
            {
                "instances": [
                    {
                        "name": "web",
                        "interface": "web",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "enabled": False,
                        "extra_body": {"private": float("nan")},
                    }
                ]
            },
            "instances[0].extra_body",
        ),
        ({"api_endpoint": "private"}, "api_endpoint"),
        ({"protocol": "gemini"}, "protocol"),
    ],
)
def test_llm_declaration_rejects_invalid_supplied_fields(
    fields: dict[str, object], path: str
) -> None:
    table = _llm() | fields
    with pytest.raises(ConfigFailure) as caught:
        declare({"providers": {"primary": table}})
    assert f"providers.primary.{path}" in str(caught.value)
    assert "private" not in str(caught.value)


@pytest.mark.parametrize("in_row", [False, True])
def test_llm_connection_fields_point_to_credentials(in_row: bool) -> None:
    misplaced = {"api_url": "private"}
    table = _llm()
    table.update({"instances": [misplaced]} if in_row else misplaced)
    with pytest.raises(ConfigFailure) as caught:
        declare({"providers": {"primary": table}})
    path = "providers.primary.instances[0]" if in_row else "providers.primary"
    assert f"{path}.api_url" in str(caught.value)
    assert "providers.primary.credentials[].api_url" in str(caught.value)
    assert "private" not in str(caught.value)


def test_two_named_processing_instances_can_share_one_model() -> None:
    rows = [
        {
            "protocol": "openai",
            "endpoint": "responses",
            "interface": "processing",
            "name": "A",
            "enabled": True,
            "model": "fixed",
        },
        {
            "protocol": "openai",
            "endpoint": "responses",
            "interface": "processing",
            "name": "a",
            "enabled": True,
            "model": "fixed",
        },
    ]
    table = _llm(instances=rows)
    (provider,) = declare({"providers": {"primary": table}})
    assert [instance.key.instance for instance in provider.instances] == ["A", "a"]
    first, second = (instance.invocation for instance in provider.instances)
    assert first == second == LLMInvocation("primary", "fixed")
    assert first is not second


def test_stage_only_llm_loads_without_becoming_a_search_or_fetch_target() -> None:
    data = tomllib.loads("""
        [providers.reviewer]
        type = "llm"
        credentials = [{api_url = "https://test.example", api_key_env = "KEY_C"}]
        [[providers.reviewer.instances]]
        name = "processing"
        protocol = "openai"
        endpoint = "responses"
        interface = "processing"
        enabled = true
        model = "review"
        [providers.common]
        type = "llm"
        credentials = [{api_url = "https://test.example", api_key_env = "KEY_C"}]
        [[providers.common.instances]]
        name = "processing"
        protocol = "openai"
        endpoint = "chat_completions"
        interface = "processing"
        enabled = true
        model = "base"
        [[providers.common.instances]]
        name = "web"
        protocol = "openai"
        endpoint = "responses"
        interface = "web"
        model = "base"
        [fetch_llm]
        providers = [{provider = "common", instance = "processing"}]
        [fetch_llm.judge]
        provider_strategy = "fill_first"
        providers = [{provider = "reviewer", instance = "processing"}]
    """)
    result = _resolve(data)
    assert [p.name for p in result.providers if p.active] == ["reviewer", "common"]
    assert [i.interface for p in result.providers for i in p.instances if i.enabled] == [
        "processing",
        "processing",
        "web",
    ]
    assert not result.fetch_order
    assert result.fetch_llm.judge.provider_strategy == "fill_first"
    assert result.fetch_llm.judge.keys == (InstanceKey("reviewer", "processing"),)
    assert result.fetch_llm.public_pool.keys == (InstanceKey("common", "processing"),)
    assert not result.fetch_llm.safety.keys


@pytest.mark.parametrize(
    ("protocol", "endpoint", "options"),
    [
        ("openai", "chat_completions", {"temperature": 0.5}),
        ("openai", "responses", {"store": False}),
        ("anthropic", "messages", {"max_tokens": 16, "stream": False}),
        ("gemini", "interactions", {"background": False}),
    ],
)
def test_llm_invocations_are_independent_per_interface_and_pool(
    protocol: str, endpoint: str, options: dict[str, object]
) -> None:
    body = {**options, "vendor": {"nested": [1]}}
    table = _llm(
        instances=[
            *(
                {
                    "name": key,
                    "protocol": protocol,
                    "endpoint": endpoint,
                    "interface": key,
                    "enabled": True,
                    "model": key,
                    "extra_body": body,
                }
                for key in ("web", "academic", "fetch")
            ),
            {
                "name": "processing",
                "protocol": protocol,
                "endpoint": endpoint,
                "interface": "processing",
                "enabled": True,
                "model": "stage",
                "extra_body": options,
            },
        ],
    )
    stage = {"provider": "local", "instance": "processing"}
    result = _resolve({"providers": {"local": table}, "fetch_llm": {"providers": [stage]}})
    (provider,) = result.providers
    assert provider.active
    assert {(i.protocol, i.endpoint) for i in provider.instances} == {(protocol, endpoint)}
    assert tuple(item.interface for item in provider.instances) == (
        "web",
        "academic",
        "fetch",
        "processing",
    )
    for item in provider.instances[:3]:
        assert item.invocation == LLMInvocation("local", item.interface, body)
    web = provider.instances[0].invocation
    fetch = provider.instances[2].invocation
    assert isinstance(web, LLMInvocation) and isinstance(fetch, LLMInvocation)
    assert web.extra_body["vendor"] is not fetch.extra_body["vendor"]
    assert web.extra_body["vendor"] is not body["vendor"]
    assert result.fetch_llm.public_pool.keys == (InstanceKey("local", "processing"),)
    assert provider.instances[3].invocation == LLMInvocation("local", "stage", options)


@pytest.mark.parametrize(
    ("protocol", "endpoint", "entry", "field"),
    [
        ("openai", "messages", {}, "instances[0].endpoint"),
        ("openai", "responses", {"enabled": True}, "instances[0].model"),
        ("openai", "responses", {"model": "  "}, "instances[0].model"),
        ("openai", "responses", {"extra_body": []}, "instances[0].extra_body"),
        ("openai", "chat_completions", {"extra_body": {"messages": []}}, "extra_body.messages"),
        ("openai", "responses", {"extra_body": {"input": "PRIVATE"}}, "extra_body.input"),
        ("gemini", "interactions", {"extra_body": {"agent": "PRIVATE"}}, "extra_body.agent"),
        ("anthropic", "messages", {"enabled": True, "model": "m"}, "extra_body.max_tokens"),
        ("anthropic", "messages", {"extra_body": {"max_tokens": True}}, "extra_body.max_tokens"),
        ("anthropic", "messages", {"extra_body": {"max_tokens": 0}}, "extra_body.max_tokens"),
        ("anthropic", "messages", {"extra_body": {"stream": 0}}, "extra_body.stream"),
        ("openai", "responses", {"extra_body": {"store": True}}, "extra_body.store"),
        ("gemini", "interactions", {"extra_body": {"background": 1}}, "extra_body.background"),
    ],
)
def test_llm_defaults_check_supplied_fields_even_when_disabled(
    protocol: str, endpoint: str, entry: dict[str, object], field: str
) -> None:
    with pytest.raises(ConfigFailure) as failure:
        _resolve(
            _with_common_pool(
                "local",
                _llm(
                    instances=[
                        {
                            "name": "web",
                            "interface": "web",
                            "protocol": protocol,
                            "endpoint": endpoint,
                            "enabled": False,
                            **entry,
                        }
                    ]
                ),
            )
        )
    assert "providers.local" in failure.value.message
    assert field in failure.value.message
    assert "PRIVATE" not in failure.value.message


@pytest.mark.parametrize("stage", ["judge", "content_clean", "safety", "focus_summary"])
def test_each_stage_needs_coverage_even_if_fetch_is_enabled(stage: str) -> None:
    names = ("judge", "content_clean", "safety", "focus_summary")
    table = _llm(
        instances=[
            {
                "name": "fetch",
                "protocol": "openai",
                "endpoint": "responses",
                "interface": "fetch",
                "enabled": True,
                "model": "fetch",
            },
            *(
                {
                    "protocol": "openai",
                    "endpoint": "responses",
                    "name": key,
                    "interface": "processing",
                    "enabled": True,
                    "model": key,
                }
                for key in names
            ),
        ],
    )
    stages = {key: {"providers": [{"provider": "local", "instance": key}]} for key in names}
    data = {"providers": {"local": table}, "fetch_llm": stages}
    result = _resolve(data)
    assert not result.fetch_llm.public_pool.keys
    assert getattr(result.fetch_llm, stage).keys == (InstanceKey("local", stage),)
    assert result.providers[0].instances[names.index(stage) + 1].model == stage
    del stages[stage]
    with pytest.raises(ConfigFailure, match=f"fetch_llm.{stage}"):
        _resolve(data)


@pytest.mark.parametrize(
    ("provider", "model", "body", "field"),
    [
        ("local", "two", {}, "max_tokens"),
        ("common", "two", {"input": 1}, "input"),
    ],
)
def test_processing_defaults_are_independent_of_fetch(
    provider: str, model: str, body: dict[str, object], field: str
) -> None:
    protocol, endpoint = (
        ("anthropic", "messages") if provider == "local" else ("openai", "responses")
    )
    table = _llm(
        instances=[
            {
                "name": "fetch",
                "protocol": protocol,
                "endpoint": endpoint,
                "interface": "fetch",
                "enabled": True,
                "model": "fetch",
                "extra_body": {"max_tokens": 10},
            },
            {
                "name": "processing",
                "protocol": protocol,
                "endpoint": endpoint,
                "interface": "processing",
                "enabled": True,
                "model": model,
                "extra_body": body,
            },
        ],
    )
    with pytest.raises(ConfigFailure) as failure:
        _resolve(
            {
                "providers": {provider: table},
                "fetch_llm": {"providers": [{"provider": provider, "instance": "processing"}]},
            }
        )
    assert f"providers.{provider}.instances[1].extra_body.{field}" in failure.value.message


@pytest.mark.parametrize(
    ("entry", "field"),
    [
        (
            {"provider": "valyu", "instance": "m"},
            " must reference an enabled LLM processing instance",
        ),
        (
            {"provider": "antigravity", "instance": "m"},
            " must reference an enabled LLM processing instance",
        ),
        (
            {"provider": "PRIVATE", "instance": "m"},
            " must reference an enabled LLM processing instance",
        ),
        ({"provider": "local"}, ".instance"),
        (
            {"provider": "local", "instance": "one"},
            " duplicates fetch_llm.content_clean.providers[0]",
        ),
        ({"provider": "local", "model": "one", "extra_body": {"other": 1}}, ".model was removed"),
        ({"provider": "local", "model": "two"}, ".model was removed"),
        ({"provider": "common", "model": "two", "extra_body": {"input": 1}}, ".model was removed"),
    ],
)
def test_stage_validates_original_index_without_inheriting_fetch_defaults(
    entry: dict[str, object], field: str
) -> None:
    table = _llm(
        instances=[
            {
                "name": "fetch",
                "protocol": "anthropic",
                "endpoint": "messages",
                "interface": "fetch",
                "enabled": True,
                "model": "fetch",
                "extra_body": {"max_tokens": 10},
            },
            {
                "protocol": "anthropic",
                "endpoint": "messages",
                "interface": "processing",
                "name": "one",
                "enabled": True,
                "model": "one",
                "extra_body": {"max_tokens": 20},
            },
        ],
    )
    data = _with_common_pool("local", table)
    providers = data["providers"]
    fetch = data["fetch_llm"]
    assert isinstance(providers, dict) and isinstance(fetch, dict)
    providers.update(valyu={}, antigravity={})
    first = {"provider": "local", "instance": "one"}
    fetch["content_clean"] = {"providers": [first, entry]}
    with pytest.raises(ConfigFailure) as failure:
        _resolve(data)
    assert f"fetch_llm.content_clean.providers[1]{field}" in failure.value.message
    assert "PRIVATE" not in failure.value.message


def test_antigravity_binds_a_member_policy_and_optional_models() -> None:
    table = {
        "credentials": [
            {
                "command": "/opt/Agent Tools/agy",
                "timeout_seconds": 12.5,
                "pass_env": ["TEST_NAME"],
                "max_concurrency": 2,
                "min_interval_seconds": 0.5,
                "rate_limits": [{"requests": 3, "period_seconds": 10}],
            }
        ],
        "instances": [
            {"name": "web", "interface": "web", "enabled": True},
            {"name": "academic", "interface": "academic", "enabled": True, "model": "papers"},
            {"name": "fetch", "interface": "fetch", "enabled": True, "model": "page"},
        ],
    }
    provider = _resolve(_with_common_pool("antigravity", table)).providers[0]
    assert provider.active
    (agent,) = provider.credentials
    assert isinstance(agent, AgentCredential)
    assert agent.command == "/opt/Agent Tools/agy"
    assert agent.timeout_seconds == 12.5
    assert agent.pass_env == ("TEST_NAME",)
    assert agent.max_concurrency == 2
    assert agent.rate_policy.min_interval_seconds == 0.5
    (window,) = agent.rate_policy.windows
    assert (window.requests, window.period_seconds) == (3, 10)
    assert {item.interface: item.invocation for item in provider.instances} == {
        "web": AgentInvocation("antigravity"),
        "academic": AgentInvocation("antigravity", "papers"),
        "fetch": AgentInvocation("antigravity", "page"),
    }


@pytest.mark.parametrize(
    ("table", "field"),
    [
        ({"harness": "antigravity"}, "harness"),
        ({"credentials": [None]}, "credentials[0]"),
        ({"use_proxy": True}, "use_proxy"),
        ({"credentials": [{"command": "agy --PRIVATE"}]}, "credentials[0].command"),
        ({"credentials": [{"command": "/opt/agy | PRIVATE"}]}, "credentials[0].command"),
        ({"credentials": [{"timeout_seconds": False}]}, "credentials[0].timeout_seconds"),
        ({"credentials": [{"timeout_seconds": 10**400}]}, "credentials[0].timeout_seconds"),
        ({"credentials": [{"pass_env": ["PRIVATE=value"]}]}, "credentials[0].pass_env"),
        (
            {"credentials": [{"rate_limits": [{"requests": -1, "period_seconds": 1}]}]},
            "credentials[0].rate_limits[0].requests",
        ),
        (
            {"instances": [{"name": "web", "interface": "academic", "model": " --PRIVATE"}]},
            "instances[0].model",
        ),
        (
            {
                "instances": [
                    {"name": "web", "interface": "web", "enabled": True, "model": "PRIVATE\n"}
                ]
            },
            "instances[0].model",
        ),
        (
            {"instances": [{"name": "web", "interface": "fetch", "extra_body": {}}]},
            "instances[0].extra_body",
        ),
        (
            {"instances": [{"name": "web", "interface": "fetch", "command": "PRIVATE"}]},
            "instances[0].command",
        ),
    ],
)
def test_antigravity_rejects_unsafe_or_http_fields(table: dict[str, object], field: str) -> None:
    table.setdefault("instances", [{"name": "web", "interface": "web"}])
    with pytest.raises(ConfigFailure) as failure:
        _resolve(_with_common_pool("antigravity", table))
    assert f"providers.antigravity.{field}" in failure.value.message
    assert "PRIVATE" not in failure.value.message


def test_fetch_interface_alone_is_not_a_postprocessing_pool() -> None:
    table = _llm(
        instances=[
            {
                "name": "fetch",
                "protocol": "openai",
                "endpoint": "chat_completions",
                "interface": "fetch",
                "enabled": True,
                "model": "page",
            }
        ],
    )
    with pytest.raises(ConfigFailure, match=r"fetch_llm\.judge"):
        _resolve({"providers": {"local": table}})


def test_disabled_anthropic_interface_may_omit_required_values() -> None:
    table = _llm(
        instances=[
            {
                "name": "web",
                "interface": "web",
                "protocol": "anthropic",
                "endpoint": "messages",
                "enabled": False,
                "extra_body": {"stream": False},
            }
        ]
    )
    (provider,) = declare({"providers": {"local": table}})
    assert not provider.active
    assert not any(item.enabled for item in provider.instances)


class _OnlyCommonKey(Mapping[str, str]):
    def __len__(self) -> int:
        return 1

    def __iter__(self) -> Iterator[str]:
        yield "KEY_C"

    def __getitem__(self, key: str) -> str:
        assert key == "KEY_C", "disabled provider read the environment"
        return "synthetic"


def _resolve_with_processor(name: str, table: dict[str, object]) -> ResolvedConfig:
    data = tomllib.loads(PROCESSOR_TOML + PUBLIC_POOL_TOML)
    data["providers"][name] = table
    return resolve_config(data, builtin_definitions(), {"KEY_C": "test", "POST_KEY": "post"})


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("interface", ["web", "processing"])
@pytest.mark.parametrize(
    "body",
    [
        {"api_key": "PRIVATE"},
        {"headers": {"custom": "PRIVATE"}},
        {"authorization": "PRIVATE"},
        {"api_url": "PRIVATE"},
        {"tools": [{"X-Api-Key": "PRIVATE"}]},
    ],
)
def test_llm_instance_rejects_protected_defaults(
    enabled: bool, interface: str, body: dict[str, object]
) -> None:
    row = {
        "name": "web",
        "protocol": "openai",
        "endpoint": "responses",
        "enabled": enabled,
        "interface": interface,
        "model": "same",
        "extra_body": body,
    }
    table = _llm(
        instances=[
            {
                "interface": "web",
                "protocol": "openai",
                "endpoint": "responses",
                "enabled": False,
                "name": "other",
            },
            row,
        ]
    )
    with pytest.raises(ConfigFailure) as failure:
        _resolve_with_processor("primary", table)
    assert "providers.primary.instances[1].extra_body" in failure.value.message
    assert "PRIVATE" not in failure.value.message


def test_processing_instance_preserves_nested_custom_fields() -> None:
    body = {"tools": [{"enabled": True, "model": "custom", "strategy": "other"}]}
    row = {
        "name": "processing",
        "protocol": "openai",
        "endpoint": "responses",
        "enabled": True,
        "interface": "processing",
        "model": "same",
        "extra_body": body,
    }
    table = _llm(instances=[row])
    (provider,) = declare({"providers": {"primary": table}})
    assert provider.instances[0].invocation == LLMInvocation("primary", "same", body)


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("name", ["primary", "tavily"])
@pytest.mark.parametrize("host", ["例子..test", "999.999.999.999"])
def test_instance_rejects_url_invalid_for_httpx(name: str, enabled: bool, host: str) -> None:
    table: dict[str, object] = (
        _llm(
            instances=[
                {
                    "name": "web",
                    "interface": "web",
                    "protocol": "openai",
                    "endpoint": "responses",
                    "enabled": enabled,
                    "model": "same",
                }
            ]
        )
        if name == "primary"
        else {
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": enabled}
            ]
        }
    )
    table["credentials"] = [{"api_url": f"https://{host}/PRIVATE", "api_key_env": "KEY_C"}]
    with pytest.raises(ConfigFailure) as failure:
        connect({"providers": {name: table}}, {"KEY_C": "test"})
    assert f"providers.{name}.credentials[0].api_url" in failure.value.message
    assert host not in failure.value.message and "PRIVATE" not in failure.value.message
    assert failure.value.__context__ is None


def test_second_member_query_key_invalidates_only_the_named_declaration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = Mock()
    monkeypatch.setattr("httpx.AsyncClient", http)
    first = {
        "api_key_env": "SYNTHETIC",
        "search_api_url": "https://one.test?region=PRIVATE",
        "fetch_api_url": "https://one.test?other=PRIVATE",
    }
    second = {**first, "search_api_url": "https://two.test?ten%61nt=PRIVATE"}
    table = {
        "instances": [
            {"interface": "web", "endpoint": "search", "enabled": True, "name": "basic"},
            {
                "interface": "web",
                "endpoint": "search",
                "enabled": True,
                "name": "custom",
                "extra_body": {"tenant": "PRIVATE"},
            },
        ],
        "credentials": [first, second],
    }
    data = {"providers": {"tinyfish": table}}
    with pytest.raises(ConfigFailure) as failure:
        connect(data, {"SYNTHETIC": "PRIVATE"})
    assert failure.value.message == (
        "Invalid provider options at providers.tinyfish.instances[1].extra_body "
        "for providers.tinyfish.credentials[1]"
    )
    assert failure.value.__context__ is None
    http.assert_not_called()


def test_invalid_second_credential_fails_before_any_client_is_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    http = Mock()
    process = Mock()
    monkeypatch.setattr("httpx.AsyncClient", http)
    monkeypatch.setattr("asyncio.create_subprocess_exec", process)
    first = {
        "api_key_env": "KEY_A",
        "search_api_url": "https://private.test/search",
        "fetch_api_url": "https://private.test/fetch",
    }
    second = {**first, "api_key_env": "KEY_B"}
    del second["fetch_api_url"]
    table = {
        "instances": [
            {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
            {"name": "fetch", "interface": "fetch", "endpoint": "fetch", "enabled": True},
        ],
        "credentials": [first, second],
    }
    data = _with_common_pool("tinyfish", table)
    with pytest.raises(ConfigFailure) as failure:
        _resolve(data, {"KEY_A": "first", "KEY_B": "second", "KEY_C": "common"})
    assert "providers.tinyfish.credentials[1].fetch_api_url" in failure.value.message
    assert "private.test" not in failure.value.message
    table.pop("instances")
    assert not connect(data, _OnlyCommonKey())[0].active
    http.assert_not_called()
    process.assert_not_called()


@pytest.mark.parametrize("name", ["tinyfish", "apify"])
@pytest.mark.parametrize("missing", ["search_api_url", "fetch_api_url"])
def test_split_endpoint_factories_require_both_urls(name: str, missing: str) -> None:
    member = {
        "api_key_env": "KEY_C",
        "search_api_url": "https://private.test/search",
        "fetch_api_url": "https://private.test/fetch",
    }
    endpoint = "search" if name == "tinyfish" else "web_search"
    data = _with_common_pool(
        name,
        {
            "instances": [{"name": "web", "interface": "web", "endpoint": endpoint}],
            "credentials": [member],
        },
    )
    _resolve(data)
    del member[missing]
    with pytest.raises(ConfigFailure) as failure:
        _resolve(data)
    assert f"providers.{name}.credentials[0].{missing}" in failure.value.message


def test_members_inherit_only_registered_settings_and_keep_order() -> None:
    first = {"api_key_env": "KEY_A", "api_url": "https://one.test", "fetch_zone": "one"}
    second = {"api_key_env": "KEY_B", "api_url": "https://two.test", "search_zone": "two"}
    table = {
        "use_proxy": False,
        "credential_strategy": "fill_first",
        "search_zone": "search",
        "fetch_zone": "fetch",
        "instances": [
            {"interface": "web", "endpoint": "request", "name": "web", "enabled": True},
            {"endpoint": "request", "interface": "fetch", "name": "fetch", "enabled": True},
        ],
        "credentials": [first, second],
    }
    data = _with_common_pool("brightdata", table)
    keys = {"KEY_A": "alpha", "KEY_B": "beta", "KEY_C": "common"}
    provider = _resolve(data, keys).providers[0]
    assert not provider.use_proxy and provider.credential_strategy == "fill_first"
    first.clear()
    second.clear()
    assert [c.api_key_env for c in provider.http_credentials] == ["KEY_A", "KEY_B"]
    assert [dict(c.options) for c in provider.http_credentials] == [
        {"api_url": "https://one.test", "search_zone": "search", "fetch_zone": "one"},
        {"api_url": "https://two.test", "search_zone": "two", "fetch_zone": "fetch"},
    ]


@pytest.mark.parametrize(
    ("name", "member", "field"),
    [
        ("arxiv", {"query_fields": ["abs"]}, "query_fields"),
        ("arxiv", {"api_key_env": "KEY_A"}, "api_key_env"),
        ("crossref", {"contact_email_env": 1}, "contact_email_env"),
        ("brightdata", {"search_zone": ""}, "search_zone"),
        ("valyu", {"extra_body": {}}, "extra_body"),
        ("valyu", {"api_url": "https://[PRIVATE"}, "api_url"),
        ("valyu", {"api_key_env": []}, "api_key_env"),
        ("valyu", {"max_concurrency": True}, "max_concurrency"),
        ("valyu", {"min_interval_seconds": float("inf")}, "min_interval_seconds"),
        ("valyu", {"rate_limits": [False]}, "rate_limits[0]"),
        ("valyu", {"contact_email_env": "KEY_A"}, "contact_email_env"),
        ("valyu", {"credential_strategy": "round_robin"}, "credential_strategy"),
    ],
)
def test_disabled_member_still_checks_explicit_fields(
    name: str, member: dict[str, object], field: str
) -> None:
    with pytest.raises(ConfigFailure) as failure:
        connect({"providers": {name: {"credentials": [member]}}}, _OnlyCommonKey())
    assert f"providers.{name}.credentials[0].{field}" in failure.value.message
    assert failure.value.__context__ is None
    assert "PRIVATE" not in failure.value.message


@pytest.mark.parametrize(
    ("name", "endpoint", "interface", "member", "field"),
    [
        ("valyu", "search", "web", {"api_url": "https://test.example"}, "api_key_env"),
        (
            "valyu",
            "search",
            "academic",
            {"api_key_env": "MISSING", "api_url": "https://test.example"},
            "api_key_env",
        ),
        ("unpaywall", "doi", "resolve", {}, "contact_email_env"),
        ("unpaywall", "doi", "resolve", {"contact_email_env": "MISSING"}, "contact_email_env"),
        ("openalex", "works", "academic", {}, "api_key_env"),
        ("youcom", "search", "web", {}, "api_key_env"),
        (
            "youcom",
            "search",
            "web",
            {"api_url": "https://api.you.com/mcp/free", "api_key_env": "KEY_C"},
            "api_key_env",
        ),
        (
            "epochal",
            "search",
            "web",
            {"api_url": "http://PRIVATE", "api_key_env": "KEY_C"},
            "api_url",
        ),
        (
            "alphaxiv",
            "get_paper_content",
            "fetch",
            {"api_url": "http://PRIVATE", "api_key_env": "KEY_C"},
            "api_url",
        ),
        (
            "alphaxiv",
            "discover_papers",
            "academic",
            {"api_url": "http://PRIVATE", "api_key_env": "KEY_C"},
            "api_url",
        ),
    ],
)
def test_active_members_require_valid_authentication_and_transport(
    name: str, endpoint: str, interface: str, member: dict[str, object], field: str
) -> None:
    entry: dict[str, object] = {
        "name": endpoint,
        "endpoint": endpoint,
        "enabled": True,
        "interface": interface,
    }
    if name == "alphaxiv" and interface == "academic":
        entry["extra_body"] = {"difficulty": 3}
    table = {"instances": [entry], "credentials": [member]}
    with pytest.raises(ConfigFailure) as failure:
        connect({"providers": {name: table}}, {"KEY_C": "synthetic"})
    assert f"providers.{name}.credentials[0]" in failure.value.message
    assert field in failure.value.message
    assert failure.value.__context__ is None
    assert "PRIVATE" not in failure.value.message


@pytest.mark.parametrize(
    ("member", "field"),
    [
        ({"api_key_env": "KEY_C"}, "api_url"),
        ({"api_url": "https://test.example"}, "api_key_env"),
        ({"api_url": "ftp://PRIVATE", "api_key_env": "KEY_C"}, "api_url"),
    ],
)
def test_stage_only_llm_checks_every_connection(member: dict[str, object], field: str) -> None:
    table = _llm(
        instances=[
            {
                "name": "processing",
                "protocol": "openai",
                "endpoint": "responses",
                "interface": "processing",
                "enabled": True,
                "model": "base",
            }
        ],
    )
    table["credentials"] = [member]
    data = _with_common_pool("reviewer", table)
    providers = data["providers"]
    assert isinstance(providers, dict)
    providers["common"]["instances"].append(unused_web())
    data["fetch_llm"] = {"providers": [{"provider": "reviewer", "instance": "processing"}]}
    with pytest.raises(ConfigFailure) as failure:
        _resolve(data)
    assert "providers.reviewer.credentials[0]" in failure.value.message
    assert field in failure.value.message


def test_public_service_defaults_and_optional_authentication_are_preserved() -> None:
    table = {
        "instances": [
            {
                "name": "paper_search",
                "interface": "academic",
                "endpoint": "paper_search",
                "enabled": True,
            }
        ],
        "credentials": [{}, {"api_key_env": "KEY_A"}],
    }
    keys = {"KEY_A": "academic", "KEY_C": "common"}
    provider = _resolve(_with_common_pool("semantic_scholar", table), keys).providers[0]
    anonymous, keyed = provider.http_credentials
    assert anonymous.api_key is None
    assert keyed.api_key is not None and keyed.api_key.reveal() == "academic"
    assert not keyed.options
    fields = ["abs", "ti"]
    data = _with_common_pool(
        "arxiv",
        {
            "instances": [
                {"name": "query", "interface": "academic", "endpoint": "query", "enabled": True}
            ],
            "credentials": [{}],
            "query_fields": fields,
        },
    )
    (credential,) = _resolve(data).providers[0].http_credentials
    fields.clear()
    assert credential.options["query_fields"] == ("abs", "ti")
    with pytest.raises(ConfigFailure, match="query_fields"):
        _resolve(data)


def test_every_transport_checks_defaults_and_binds_endpoint_query_keys() -> None:
    web: dict[str, object] = {
        "name": "search",
        "interface": "web",
        "endpoint": "search",
        "enabled": True,
    }
    members = [{"api_key_env": "KEY_C"}, {"api_url": "https://api.you.com/mcp/free"}]
    table = {"instances": [web], "credentials": members}
    data = _with_common_pool("youcom", table)
    assert _resolve(data).providers[0].transport_kinds == ("rest", "free_mcp")
    web["extra_body"] = {"mcp-method": "PRIVATE"}
    with pytest.raises(ConfigFailure, match=r"providers.youcom.instances\[0\].extra_body"):
        _resolve(data)

    first = {"api_key_env": "KEY_C", "fetch_api_url": "https://private.test/fetch"}
    table["credentials"] = [
        {**first, "search_api_url": "https://one.test"},
        {**first, "search_api_url": "https://two.test?ten%61nt=PRIVATE"},
    ]
    web["extra_body"] = {"tenant": "PRIVATE"}
    with pytest.raises(ConfigFailure) as failure:
        _resolve(_with_common_pool("tinyfish", table))
    assert "providers.tinyfish.instances[0].extra_body" in failure.value.message
    assert "PRIVATE" not in failure.value.message
    web.pop("extra_body")
    provider = _resolve(_with_common_pool("tinyfish", table)).providers[0]
    policy = provider.instances[0].policy
    assert policy is not None and policy.endpoint_query_keys == {"tenant"}
    assert "private.test" not in repr(provider) and "PRIVATE" not in repr(provider)


def test_unpaywall_checks_defaults_with_each_resolved_contact() -> None:
    table = {
        "instances": [
            {
                "name": "doi",
                "interface": "resolve",
                "endpoint": "doi",
                "enabled": True,
                "extra_body": {"custom": "test"},
            }
        ],
        "credentials": [{"contact_email_env": "FIRST"}, {"contact_email_env": "SECOND"}],
    }
    data = {"providers": {"unpaywall": table}}
    env = {"KEY_C": "synthetic", "FIRST": "one@example.test", "SECOND": "two@example.test"}
    first, second = connect(data, env)[0].http_credentials
    assert first.contact_email is not None and first.contact_email.reveal() == env["FIRST"]
    assert second.contact_email is not None and second.contact_email.reveal() == env["SECOND"]
    env["SECOND"] = "PRIVATE" * 10_000
    with pytest.raises(ConfigFailure) as failure:
        connect(data, env)
    assert "providers.unpaywall.instances[0].extra_body" in failure.value.message
    assert "credentials[1]" in failure.value.message
    assert "PRIVATE" not in failure.value.message
    assert failure.value.__context__ is None


def test_disabled_youcom_does_not_require_a_transport() -> None:
    data: dict[str, object] = {"providers": {"youcom": {"credentials": [{}]}}}
    (provider,) = connect(data, _OnlyCommonKey())
    assert not provider.active and not provider.credentials


def test_registered_factories_receive_only_their_own_options() -> None:
    catalog = builtin_definitions()
    validated = Mock()
    academic = replace(catalog["valyu"], name="papers", validate_config=validated)
    definitions = {**catalog, "papers": academic}
    member = {"api_key_env": "KEY_C", "api_url": "https://private.test"}
    table = {
        "instances": [
            {"name": "request", "interface": "web", "endpoint": "request", "enabled": True}
        ],
        "search_zone": "search",
        "fetch_zone": "fetch",
        "credentials": [member],
    }
    data = _with_common_pool("brightdata", table)
    providers = data["providers"]
    assert isinstance(providers, dict)
    providers["papers"] = {
        "instances": [
            {"name": "search", "endpoint": "search", "interface": "academic", "enabled": True}
        ],
        "credentials": [member],
    }
    resolved = resolve_config(data, definitions, {"KEY_C": "synthetic"})
    web, common, papers = resolved.providers
    assert [web.name, common.name, papers.name] == ["brightdata", "common", "papers"]
    (credential,) = web.http_credentials
    validated.assert_called_once_with({"api_url": member["api_url"]}, True)
    assert credential.options_for(academic) == {"api_url": member["api_url"]}
    assert credential.options_for(catalog["brightdata"]) == credential.options
    assert papers.http_credentials[0].options == {"api_url": member["api_url"]}
    assert credential.quota_ref is papers.http_credentials[0].quota_ref


@pytest.mark.parametrize(
    ("name", "endpoint", "member", "field"),
    [
        ("tinyfish", "search", {"search_api_url": "https://one.test"}, "fetch_api_url"),
        ("apify", "web_fetch", {"fetch_api_url": "https://one.test"}, "search_api_url"),
        ("crossref", "works", {"api_url": "http://PRIVATE"}, "api_url"),
        ("unpaywall", "doi", {}, "contact_email_env"),
        ("semantic_scholar", "paper_search", {"api_key_env": "EMPTY"}, "api_key_env"),
        ("youcom", "search", {}, "api_key_env"),
    ],
)
def test_instance_member_must_supply_all_active_requirements(
    name: str, endpoint: str, member: dict[str, str], field: str
) -> None:
    interface = {
        "web_fetch": "fetch",
        "works": "academic",
        "doi": "resolve",
        "paper_search": "academic",
        "search": "web",
    }[endpoint]
    table = {
        "instances": [{"name": endpoint, "interface": interface, "endpoint": endpoint}],
        "credentials": [member],
    }
    with pytest.raises(ConfigFailure) as failure:
        connect({"providers": {name: table}}, {"EMPTY": ""})
    assert f"providers.{name}.credentials[0]" in failure.value.message
    assert field in failure.value.message
    assert "PRIVATE" not in failure.value.message


@pytest.mark.parametrize(
    ("name", "member", "field"),
    [
        ("deepseek", {"api_url": "https://ai-gateway.vercel.sh/PRIVATE"}, "api_url"),
        ("youcom", {"api_url": "https://api.you.com/mcp/PRIVATE"}, "api_url"),
        ("arxiv", {"api_url": "http://PRIVATE"}, "api_url"),
        ("valyu", {"rate_limits": [{"requests": False, "period_seconds": 1}]}, "requests"),
        ("valyu", {"min_interval_seconds": float("nan")}, "min_interval_seconds"),
        ("valyu", {"max_concurrency": True}, "max_concurrency"),
        ("brightdata", {"fetch_zone": ""}, "fetch_zone"),
    ],
)
def test_instance_disabled_provider_rejects_invalid_explicit_settings(
    name: str, member: dict[str, object], field: str
) -> None:
    with pytest.raises(ConfigFailure) as failure:
        connect({"providers": {name: {"credentials": [member]}}}, _OnlyCommonKey())
    assert f"providers.{name}.credentials[0]" in failure.value.message
    assert field in failure.value.message
    assert "PRIVATE" not in failure.value.message
    assert failure.value.__context__ is None


def test_instance_disabled_provider_defers_required_values_and_member_allocation() -> None:
    disabled, missing, agent = connect(
        {
            "providers": {
                "deepseek": {
                    "instances": [
                        {
                            "name": "search",
                            "interface": "web",
                            "endpoint": "search",
                            "enabled": False,
                        }
                    ],
                    "credentials": [{"api_key_env": "UNUSED"}],
                },
                "youcom": {"credentials": [{}]},
                "antigravity": {
                    "credentials": [{}],
                    "instances": [{"name": "web", "interface": "web", "enabled": True}],
                },
            }
        },
        _OnlyCommonKey(),
    )
    assert not disabled.active and not disabled.credentials and not disabled.transport_kinds
    assert not missing.active and not missing.credentials
    assert agent.active and agent.credentials == (AgentCredential(),)


@pytest.mark.parametrize("field", ["search_api_url", "fetch_api_url"])
def test_instance_apify_checks_partial_disabled_addresses(field: str) -> None:
    member = {field: "https://test.example/actor", "api_key_env": "UNUSED"}
    data = {"providers": {"apify": {"credentials": [member]}}}
    (disabled,) = connect(data, _OnlyCommonKey())
    assert not disabled.active and not disabled.credentials
    member[field] += "#PRIVATE"
    with pytest.raises(ConfigFailure) as failure:
        connect(data, _OnlyCommonKey())
    assert f"providers.apify.credentials[0].{field}" in failure.value.message
    assert "PRIVATE" not in failure.value.message
    assert failure.value.__context__ is None


def test_instance_factory_must_accept_member_auth_before_construction() -> None:
    from typing import Never

    from agent_search_gateway.config.connections import bind_connections
    from agent_search_gateway.config.declarations import parse_declarations
    from agent_search_gateway.providers.native.registry import builtin_definitions

    def incompatible(*, api_url: str) -> Never:
        raise AssertionError("factory must not be invoked")

    tavily = builtin_definitions()["tavily"]
    search = tavily.endpoints["search"]
    binding = replace(search.bindings["web"], factory=incompatible)
    endpoint = replace(search, bindings={"web": binding})
    catalog = {"tavily": replace(tavily, endpoints={"search": endpoint})}
    table = {
        "instances": [
            {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
        ],
        "credentials": [{"api_url": "https://PRIVATE.test", "api_key_env": "A"}],
    }
    data = {"providers": {"tavily": table}}
    with pytest.raises(ConfigFailure) as failure:
        bind_connections(data, parse_declarations(data, catalog), catalog, {"A": "PRIVATE"})
    assert "providers.tavily.credentials[0]" in failure.value.message
    assert "providers.tavily.instances[0]" in failure.value.message
    assert "api_key_env" in failure.value.message
    assert "PRIVATE" not in failure.value.message
    assert failure.value.__context__ is None
