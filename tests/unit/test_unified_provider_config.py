import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent_search_gateway.config.resolve import ResolvedConfig, resolve_config
from agent_search_gateway.contracts.execution import AgentInvocation, LLMInvocation
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.provider_config import ProviderSet, resolve_providers
from agent_search_gateway.providers.academic.defaults import (
    build_default_academic_registry,
    build_default_oa_resolver_registry,
)
from agent_search_gateway.providers.academic.registry import AcademicProviderRegistry
from agent_search_gateway.providers.defaults import build_default_registry
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.instance_config import PROCESSOR_TOML, PUBLIC_POOL_TOML, connect, declare


@pytest.mark.parametrize("second", [{}, {"interface": "academic"}, {"name": "search"}])
def test_native_declaration_default_name_collisions(second: dict[str, object]) -> None:
    with pytest.raises(ConfigFailure) as caught:
        declare({"providers": {"valyu": {"search": [{}, second]}}})
    assert "providers.valyu.search[0]" in str(caught.value)
    assert "providers.valyu.search[1]" in str(caught.value)


def test_native_declaration_keeps_exact_names_endpoint_order_and_binding() -> None:
    from agent_search_gateway.contracts.instances import InstanceKey
    from agent_search_gateway.providers.native.registry import builtin_definitions

    valyu, tavily = declare(
        tomllib.loads("""
        [[providers.valyu.contents]]
        [[providers.valyu.credentials]]
        api_key_env = "UNSET"
        [[providers.valyu.search]]
        name = "Fast:/a.b"
        [[providers.valyu.search]]
        name = "fast:/a.b"
        interface = "academic"
        enabled = true
        [[providers.tavily.extract]]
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
    assert last.path == "providers.valyu.search[1]"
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
        ("[providers.doubao.fetch]", "providers.doubao.fetch", "[[providers.doubao.fetch]]"),
        ("[providers.arxiv.academic]", "providers.arxiv.academic", "query"),
        ("[providers.unpaywall.resolve]", "providers.unpaywall.resolve", "doi"),
        ("[providers.tavily]\ntype='llm'", "providers.tavily", "reserved"),
        ("[providers.antigravity]\ntype='llm'", "providers.antigravity", "reserved"),
        ("[[providers.tavily.private_unknown]]", "providers.tavily", "extract"),
        ("[providers.tavily]\nsearch=[false]", "providers.tavily.search[0]", "table"),
        ("[providers.tavily]\napi_url='private_url'", "providers.tavily.api_url", "credentials"),
        ("[providers.firecrawl]\nsearch_limit=2", "search_limit", "search[].extra_body.limit"),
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
        declare({"providers": {"linkup": {"search": [{"enabled": True}, {}]}}})
    assert "providers.linkup.search[0]" in str(caught.value)
    assert "providers.linkup.search[1]" in str(caught.value)


def test_native_declaration_uses_only_the_injected_catalog() -> None:
    from agent_search_gateway.config.declarations import parse_declarations
    from agent_search_gateway.providers.native.registry import builtin_definitions

    data: dict[str, object] = {"providers": {"tavily": {"search": [{}]}}}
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
        parse_declarations({"providers": {"tavily": {"search": [{"extra_body": {}}]}}}, catalog)


def test_native_declaration_endpoint_array_named_fetch_is_valid() -> None:
    (doubao,) = declare(tomllib.loads("[[providers.doubao.fetch]]\nenabled = true"))
    assert doubao.instances[0].interface == "fetch"


def _resolve(data: dict[str, object], environ: Mapping[str, str] | None = None) -> ProviderSet:
    return resolve_providers(
        data,
        build_default_registry(),
        {"KEY_C": "synthetic"} if environ is None else environ,
        academic_registry=build_default_academic_registry(),
        oa_resolver_registry=build_default_oa_resolver_registry(),
    )


def _llm(protocol: str, endpoint: str, **interfaces: object) -> dict[str, object]:
    return {
        "type": "llm",
        "protocol": protocol,
        "api_endpoint": endpoint,
        "credentials": [{"api_url": "https://test.example", "api_key_env": "KEY_C"}],
        **interfaces,
    }


def _with_common_pool(name: str, table: Mapping[str, object]) -> dict[str, object]:
    return {
        "providers": {
            name: table,
            "common": _llm("openai", "responses"),
        },
        "fetch_llm": {"providers": [{"provider": "common", "model": "base"}]},
    }


def test_disabled_explicit_name_collides_with_implicit_endpoint_name(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    original = b"""
        [[providers.tavily.search]]
        enabled = true
        [[providers.tavily.extract]]
        enabled = false
        name = "search"
    """
    config.write_bytes(original)
    with pytest.raises(ConfigFailure) as caught:
        declare(tomllib.loads(config.read_text()))
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert "providers.tavily.search[0]" in str(caught.value)
    assert "providers.tavily.extract[0]" in str(caught.value)
    assert config.read_bytes() == original


def test_valyu_defaults_are_owned_by_each_enabled_interface() -> None:
    data = tomllib.loads("""
        [providers.valyu]
        credential_strategy = "fill_first"
        [[providers.valyu.credentials]]
        api_url = "https://api.valyu.ai"
        api_key_env = "KEY_C"
        [providers.valyu.web]
        enabled = true
        extra_body.max_num_results = 5
        [providers.valyu.academic]
        enabled = true
        extra_body.max_num_results = 10
        [providers.valyu.fetch]
        enabled = true
        extra_body.extract_effort = "normal"
    """)
    for enabled in (True, False):
        data["providers"]["valyu"]["academic"]["enabled"] = enabled
        result = _resolve(_with_common_pool("valyu", data["providers"]["valyu"]))
        valyu = result.providers[0]
        assert valyu.name == "valyu"
        assert valyu.credential_strategy == "fill_first"
        expected = ("web", "academic", "fetch") if enabled else ("web", "fetch")
        assert tuple(valyu.interfaces) == expected
        assert valyu.interfaces["web"].extra_body == {"max_num_results": 5}
        if enabled:
            assert valyu.interfaces["academic"].extra_body == {"max_num_results": 10}
        assert valyu.interfaces["fetch"].extra_body == {"extract_effort": "normal"}
        valyu.interfaces["web"].extra_body.clear()
        assert valyu.interfaces["web"].extra_body == {"max_num_results": 5}


@pytest.mark.parametrize("table", [{}, {"web": {}}, {"web": {"enabled": False}}])
def test_omitted_or_disabled_interface_is_inactive(table: dict[str, object]) -> None:
    provider = _resolve(_with_common_pool("linkup", table)).providers[0]
    assert not provider.active
    assert not provider.interfaces


@pytest.mark.parametrize(
    ("table", "field"),
    [
        ({"web": "PRIVATE"}, "web"),
        ({"web": {"enabled": 1}}, "web.enabled"),
        ({"resolve": {"enabled": True}}, "resolve"),
        ({"alias": "PRIVATE"}, "alias"),
        ({"search": {}}, "search"),
        ({"web": {"search": {}}}, "web.search"),
        ({"web": {"extra_body": {"search": {"custom": "PRIVATE"}}}}, "web.extra_body"),
        ({"web": {"model": "PRIVATE"}}, "web.model"),
        ({"web": {"credentials": []}}, "web.credentials"),
        ({"fetch": {"max_concurrency": 1}}, "fetch.max_concurrency"),
        ({"academic": {"rate_limits": []}}, "academic.rate_limits"),
        ({"academic": {"min_interval_seconds": 1}}, "academic.min_interval_seconds"),
        ({"academic": {"extra_body": {"query": "PRIVATE"}}}, "academic.extra_body"),
        ({"fetch": {"enabled": False, "extra_body": {"urls": "PRIVATE"}}}, "fetch.extra_body"),
        ({"web": {"extra_body": "PRIVATE"}}, "web.extra_body"),
        ({"use_proxy": 1}, "use_proxy"),
        ({"credential_strategy": "PRIVATE"}, "credential_strategy"),
    ],
)
def test_invalid_declaration_identifies_field_without_value(
    table: dict[str, object], field: str
) -> None:
    with pytest.raises(ConfigFailure) as failure:
        _resolve({"providers": {"valyu": table}})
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
    entry: dict[str, object] = {"enabled": True}
    table: dict[str, object] = {
        "credentials": [{"api_url": "https://test.example", "api_key_env": "KEY_C"}],
        interface: entry,
    }
    data = _with_common_pool(name, table)
    path = f"providers.{name}.{interface}.extra_body"
    with pytest.raises(ConfigFailure) as failure:
        _resolve(data)
    assert f"{path}.{field}" in failure.value.message

    entry["extra_body"] = {field: valid}
    provider = _resolve(data).providers[0]
    assert tuple(provider.interfaces) == (interface,)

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
        (["valyu", "valyu"], "fetch.order[1]"),
        (["PRIVATE"], "fetch.order[0]"),
        (["brave"], "fetch.order[0]"),
        (["unpaywall"], "fetch.order[0]"),
    ],
)
def test_invalid_fetch_preference_points_to_item(order: object, path: str) -> None:
    with pytest.raises(ConfigFailure) as failure:
        _resolve({"fetch": {"order": order}})
    assert path in failure.value.message
    assert "PRIVATE" not in failure.value.message


def test_fetch_order_prioritizes_enabled_names_then_follows_declarations() -> None:
    data = tomllib.loads("""
        [providers.valyu]
        credentials = [{api_url = "https://api.valyu.ai", api_key_env = "KEY_C"}]
        fetch.enabled = true
        [providers.local]
        type = "llm"
        protocol = "openai"
        api_endpoint = "responses"
        credentials = [{api_url = "https://test.example", api_key_env = "KEY_C"}]
        fetch.enabled = true
        fetch.model = "example-model"
        [providers.tavily]
        fetch.enabled = false
        [providers.antigravity]
        command = "agy"
        fetch.enabled = true
        [providers.deepseek]
        credentials = [{api_url = "https://test.example", api_key_env = "KEY_C"}]
        fetch.enabled = true
        [fetch]
        order = ["antigravity", "tavily", "exa", "local"]
        [fetch_llm]
        providers = [{provider = "local", model = "example-model"}]
    """)
    result = _resolve(data)
    assert [p.name for p in result.providers] == list(data["providers"])
    assert result.fetch_order == ("antigravity", "local", "valyu", "deepseek")
    data.pop("fetch")
    assert _resolve(data).fetch_order == ("valyu", "local", "antigravity", "deepseek")


@pytest.mark.parametrize(
    "providers",
    [
        {"valyu": _llm("openai", "responses")},
        {"antigravity": _llm("openai", "responses")},
        {"unknown": {}},
        {"unknown": {"type": "agent"}},
        {"a:b": _llm("openai", "responses")},
        {" ": _llm("openai", "responses")},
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
def test_generated_default_web_collision_includes_disabled_and_precedes_model(agent: bool) -> None:
    name = "antigravity" if agent else "primary"
    table = {} if agent else _llm("anthropic", "messages")
    table["instances"] = [{"enabled": True}, {}]
    with pytest.raises(ConfigFailure) as caught:
        declare({"providers": {name: table}})
    for index in (0, 1):
        assert f"providers.{name}.instances[{index}]" in str(caught.value)


@pytest.mark.parametrize("agent", [True, False])
@pytest.mark.parametrize("field", ["web", "academic", "fetch", "resolve"])
def test_generated_legacy_tables_point_to_instance_arrays(agent: bool, field: str) -> None:
    name = "antigravity" if agent else "primary"
    table = {} if agent else _llm("openai", "responses")
    table[field] = {"enabled": False}
    with pytest.raises(ConfigFailure) as caught:
        declare({"providers": {name: table}})
    assert f"providers.{name}.{field}" in str(caught.value)
    assert f"[[providers.{name}.instances]]" in str(caught.value)


@pytest.mark.parametrize("interface", ["web", "academic", "fetch", "processing"])
def test_llm_activation_requires_its_own_model_and_budget(interface: str) -> None:
    row: dict[str, object] = {"interface": interface}
    table = _llm("anthropic", "messages", instances=[row])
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
        ({"instances": [{"interface": "resolve"}]}, "instances[0].interface"),
        ({"instances": [{"model": " "}]}, "instances[0].model"),
        ({"instances": [{"protocol": "private"}]}, "instances[0].protocol"),
        ({"instances": [{"credentials": []}]}, "instances[0].credentials"),
        ({"instances": [{"extra_body": {"private": float("nan")}}]}, "instances[0].extra_body"),
        ({"api_endpoint": "private"}, "api_endpoint"),
        ({"protocol": "gemini"}, "protocol"),
    ],
)
def test_llm_declaration_rejects_invalid_supplied_fields(
    fields: dict[str, object], path: str
) -> None:
    table = _llm("openai", "responses") | fields
    with pytest.raises(ConfigFailure) as caught:
        declare({"providers": {"primary": table}})
    assert f"providers.primary.{path}" in str(caught.value)
    assert "private" not in str(caught.value)


@pytest.mark.parametrize("in_row", [False, True])
def test_llm_connection_fields_point_to_credentials(in_row: bool) -> None:
    misplaced = {"api_url": "private"}
    table = _llm("openai", "responses")
    table.update({"instances": [misplaced]} if in_row else misplaced)
    with pytest.raises(ConfigFailure) as caught:
        declare({"providers": {"primary": table}})
    path = "providers.primary.instances[0]" if in_row else "providers.primary"
    assert f"{path}.api_url" in str(caught.value)
    assert "providers.primary.credentials[].api_url" in str(caught.value)
    assert "private" not in str(caught.value)


def test_two_named_processing_instances_can_share_one_model() -> None:
    rows = [
        {"interface": "processing", "name": "A", "enabled": True, "model": "fixed"},
        {"interface": "processing", "name": "a", "enabled": True, "model": "fixed"},
    ]
    table = _llm("openai", "responses", instances=rows)
    (provider,) = declare({"providers": {"primary": table}})
    assert [instance.key.instance for instance in provider.instances] == ["A", "a"]
    first, second = (instance.invocation for instance in provider.instances)
    assert first == second == LLMInvocation("primary", "fixed")
    assert first is not second


def test_stage_only_llm_loads_without_becoming_a_search_or_fetch_target() -> None:
    data = tomllib.loads("""
        [providers.reviewer]
        type = "llm"
        protocol = "openai"
        api_endpoint = "responses"
        credentials = [{api_url = "https://test.example", api_key_env = "KEY_C"}]
        [providers.common]
        type = "llm"
        protocol = "openai"
        api_endpoint = "chat_completions"
        credentials = [{api_url = "https://test.example", api_key_env = "KEY_C"}]
        [fetch_llm]
        providers = [{provider = "common", model = "base"}]
        [fetch_llm.judge]
        provider_strategy = "fill_first"
        providers = [{provider = "reviewer", model = "review"}]
    """)
    result = _resolve(data)
    assert [p.name for p in result.providers if p.active] == ["reviewer", "common"]
    assert all(not p.interfaces for p in result.providers)
    assert not result.fetch_order
    assert result.fetch_llm.judge.provider_strategy == "fill_first"
    assert result.fetch_llm.judge.invocations[0].provider == "reviewer"
    assert result.fetch_llm.public_pool.invocations[0].provider == "common"
    assert not result.fetch_llm.safety.invocations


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
        protocol,
        endpoint,
        **{
            key: {"enabled": True, "model": key, "extra_body": body}
            for key in ("web", "academic", "fetch")
        },
    )
    stage = {"provider": "local", "model": "stage", "extra_body": options}
    result = _resolve({"providers": {"local": table}, "fetch_llm": {"providers": [stage]}})
    (provider,) = result.providers
    assert provider.active
    assert (provider.protocol, provider.api_endpoint) == (protocol, endpoint)
    assert tuple(provider.interfaces) == ("web", "academic", "fetch")
    for key, interface in provider.interfaces.items():
        assert interface.invocation == LLMInvocation("local", key, body)
    web = provider.interfaces["web"].invocation
    fetch = provider.interfaces["fetch"].invocation
    assert isinstance(web, LLMInvocation) and isinstance(fetch, LLMInvocation)
    assert web.extra_body["vendor"] is not fetch.extra_body["vendor"]
    assert web.extra_body["vendor"] is not body["vendor"]
    assert result.fetch_llm.public_pool.invocations == (LLMInvocation("local", "stage", options),)


@pytest.mark.parametrize(
    ("protocol", "endpoint", "entry", "field"),
    [
        ("openai", "messages", {}, "api_endpoint"),
        ("openai", "responses", {"enabled": True}, "web.model"),
        ("openai", "responses", {"model": "  "}, "web.model"),
        ("openai", "responses", {"extra_body": []}, "web.extra_body"),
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
        _resolve(_with_common_pool("local", _llm(protocol, endpoint, web=entry)))
    assert "providers.local" in failure.value.message
    assert field in failure.value.message
    assert "PRIVATE" not in failure.value.message


@pytest.mark.parametrize("stage", ["judge", "content_clean", "safety", "focus_summary"])
def test_each_stage_needs_coverage_even_if_fetch_is_enabled(stage: str) -> None:
    table = _llm("openai", "responses", fetch={"enabled": True, "model": "fetch"})
    stages = {
        key: {"providers": [{"provider": "local", "model": key}]}
        for key in ("judge", "content_clean", "safety", "focus_summary")
    }
    data = {"providers": {"local": table}, "fetch_llm": stages}
    pools = _resolve(data).fetch_llm
    assert not pools.public_pool.invocations
    assert getattr(pools, stage).invocations[0].model == stage
    del stages[stage]
    with pytest.raises(ConfigFailure, match=f"fetch_llm.{stage}"):
        _resolve(data)


@pytest.mark.parametrize(
    ("entry", "field"),
    [
        ({"provider": "valyu", "model": "m"}, ".provider"),
        ({"provider": "antigravity", "model": "m"}, ".provider"),
        ({"provider": "PRIVATE", "model": "m"}, ".provider"),
        ({"provider": "local"}, ".model"),
        ({"provider": "local", "model": "one", "extra_body": {"other": 1}}, " duplicates"),
        ({"provider": "local", "model": "two"}, ".extra_body.max_tokens"),
        ({"provider": "common", "model": "two", "extra_body": {"input": 1}}, ".extra_body.input"),
    ],
)
def test_stage_validates_original_index_without_inheriting_fetch_defaults(
    entry: dict[str, object], field: str
) -> None:
    table = _llm(
        "anthropic",
        "messages",
        fetch={"enabled": True, "model": "fetch", "extra_body": {"max_tokens": 10}},
    )
    data = _with_common_pool("local", table)
    providers = data["providers"]
    fetch = data["fetch_llm"]
    assert isinstance(providers, dict) and isinstance(fetch, dict)
    providers.update(valyu={}, antigravity={})
    first = {"provider": "local", "model": "one", "extra_body": {"max_tokens": 20}}
    fetch["content_clean"] = {"providers": [first, entry]}
    with pytest.raises(ConfigFailure) as failure:
        _resolve(data)
    assert f"fetch_llm.content_clean.providers[1]{field}" in failure.value.message
    assert "PRIVATE" not in failure.value.message


def test_antigravity_has_one_process_policy_and_optional_models() -> None:
    table = {
        "command": "/opt/Agent Tools/agy",
        "timeout_seconds": 12.5,
        "pass_env": ["TEST_NAME"],
        "max_concurrency": 2,
        "min_interval_seconds": 0.5,
        "rate_limits": [{"requests": 3, "period_seconds": 10}],
        "web": {"enabled": True},
        "academic": {"enabled": True, "model": "papers"},
        "fetch": {"enabled": True, "model": "page"},
    }
    provider = _resolve(_with_common_pool("antigravity", table)).providers[0]
    assert provider.active
    agent = provider.agent
    assert agent is not None
    assert agent.command == "/opt/Agent Tools/agy"
    assert agent.timeout_seconds == 12.5
    assert agent.pass_env == ("TEST_NAME",)
    assert agent.max_concurrency == 2
    assert agent.rate_policy.min_interval_seconds == 0.5
    (window,) = agent.rate_policy.windows
    assert (window.requests, window.period_seconds) == (3, 10)
    assert {key: item.invocation for key, item in provider.interfaces.items()} == {
        "web": AgentInvocation("antigravity"),
        "academic": AgentInvocation("antigravity", "papers"),
        "fetch": AgentInvocation("antigravity", "page"),
    }


@pytest.mark.parametrize(
    ("table", "field"),
    [
        ({"harness": "antigravity"}, "harness"),
        ({"credentials": []}, "credentials"),
        ({"use_proxy": True}, "use_proxy"),
        ({"command": "agy --PRIVATE"}, "command"),
        ({"command": "/opt/agy | PRIVATE"}, "command"),
        ({"timeout_seconds": False}, "timeout_seconds"),
        ({"timeout_seconds": 10**400}, "timeout_seconds"),
        ({"pass_env": ["PRIVATE=value"]}, "pass_env"),
        ({"rate_limits": [{"requests": -1, "period_seconds": 1}]}, "rate_limits[0].requests"),
        ({"academic": {"model": " --PRIVATE"}}, "academic.model"),
        ({"web": {"enabled": True, "model": "PRIVATE\n"}}, "web.model"),
        ({"fetch": {"extra_body": {}}}, "fetch.extra_body"),
        ({"fetch": {"command": "PRIVATE"}}, "fetch.command"),
    ],
)
def test_antigravity_rejects_unsafe_or_http_fields(table: dict[str, object], field: str) -> None:
    with pytest.raises(ConfigFailure) as failure:
        _resolve(_with_common_pool("antigravity", table))
    assert f"providers.antigravity.{field}" in failure.value.message
    assert "PRIVATE" not in failure.value.message


def test_fetch_interface_alone_is_not_a_postprocessing_pool() -> None:
    table = _llm("openai", "chat_completions", fetch={"enabled": True, "model": "page"})
    with pytest.raises(ConfigFailure, match=r"fetch_llm\.judge"):
        _resolve({"providers": {"local": table}})


def test_disabled_anthropic_interface_may_omit_required_values() -> None:
    table = _llm("anthropic", "messages", web={"enabled": False, "extra_body": {"stream": False}})
    provider = _resolve(_with_common_pool("local", table)).providers[0]
    assert not provider.active
    assert not provider.interfaces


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
    row = {"enabled": enabled, "interface": interface, "model": "same", "extra_body": body}
    table = _llm("openai", "responses", instances=[{"name": "other"}, row])
    with pytest.raises(ConfigFailure) as failure:
        _resolve_with_processor("primary", table)
    assert "providers.primary.instances[1].extra_body" in failure.value.message
    assert "PRIVATE" not in failure.value.message


def test_processing_instance_preserves_nested_custom_fields() -> None:
    body = {"tools": [{"enabled": True, "model": "custom", "strategy": "other"}]}
    row = {"enabled": True, "interface": "processing", "model": "same", "extra_body": body}
    table = _llm("openai", "responses", instances=[row])
    result = _resolve_with_processor("primary", table)
    assert result.providers[1].instances[0].invocation == LLMInvocation("primary", "same", body)


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("name", ["primary", "tavily"])
@pytest.mark.parametrize("host", ["例子..test", "999.999.999.999"])
def test_instance_rejects_url_invalid_for_httpx(name: str, enabled: bool, host: str) -> None:
    table: dict[str, object] = (
        _llm("openai", "responses", instances=[{"enabled": enabled, "model": "same"}])
        if name == "primary"
        else {"search": [{"enabled": enabled}]}
    )
    table["credentials"] = [{"api_url": f"https://{host}/PRIVATE", "api_key_env": "KEY_C"}]
    with pytest.raises(ConfigFailure) as failure:
        _resolve_with_processor(name, table)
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
        "search": [
            {"enabled": True, "name": "basic"},
            {"enabled": True, "name": "custom", "extra_body": {"tenant": "PRIVATE"}},
        ],
        "credentials": [first, second],
    }
    data = {"providers": {"tinyfish": table}}
    with pytest.raises(ConfigFailure) as failure:
        connect(data, {"SYNTHETIC": "PRIVATE"})
    assert failure.value.message == (
        "Invalid provider options at providers.tinyfish.search[1].extra_body "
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
        "web": {"enabled": True},
        "fetch": {"enabled": True},
        "credentials": [first, second],
    }
    data = _with_common_pool("tinyfish", table)
    with pytest.raises(ConfigFailure) as failure:
        _resolve(data, {"KEY_A": "first", "KEY_B": "second", "KEY_C": "common"})
    assert "providers.tinyfish.credentials[1].fetch_api_url" in failure.value.message
    assert "private.test" not in failure.value.message
    table.pop("web")
    table.pop("fetch")
    assert not _resolve(data, _OnlyCommonKey()).providers[0].active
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
    data = _with_common_pool(name, {"web": {"enabled": True}, "credentials": [member]})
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
        "web": {"enabled": True},
        "fetch": {"enabled": True},
        "credentials": [first, second],
    }
    data = _with_common_pool("brightdata", table)
    keys = {"KEY_A": "alpha", "KEY_B": "beta", "KEY_C": "common"}
    provider = _resolve(data, keys).providers[0]
    assert not provider.use_proxy and provider.credential_strategy == "fill_first"
    first.clear()
    second.clear()
    assert [c.api_key_env for c in provider.credentials] == ["KEY_A", "KEY_B"]
    assert [dict(c.options) for c in provider.credentials] == [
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
        _resolve(_with_common_pool(name, {"credentials": [member]}), _OnlyCommonKey())
    assert f"providers.{name}.credentials[0].{field}" in failure.value.message
    assert failure.value.__context__ is None
    assert "PRIVATE" not in failure.value.message


@pytest.mark.parametrize(
    ("name", "interface", "member", "field"),
    [
        ("valyu", "web", {"api_url": "https://test.example"}, "api_key_env"),
        ("valyu", "academic", {"api_key_env": "MISSING"}, "api_key_env"),
        ("unpaywall", "resolve", {}, "contact_email_env"),
        ("unpaywall", "resolve", {"contact_email_env": "MISSING"}, "contact_email_env"),
        ("openalex", "academic", {}, "api_key_env"),
        ("youcom", "web", {}, "api_key_env"),
        (
            "youcom",
            "web",
            {"api_url": "https://api.you.com/mcp/free", "api_key_env": "KEY_C"},
            "api_key_env",
        ),
        ("epochal", "web", {"api_url": "http://PRIVATE", "api_key_env": "KEY_C"}, "api_url"),
        ("alphaxiv", "fetch", {"api_url": "http://PRIVATE", "api_key_env": "KEY_C"}, "api_url"),
        ("alphaxiv", "academic", {"api_url": "http://PRIVATE", "api_key_env": "KEY_C"}, "api_url"),
    ],
)
def test_active_members_require_valid_authentication_and_transport(
    name: str, interface: str, member: dict[str, object], field: str
) -> None:
    entry: dict[str, object] = {"enabled": True}
    if name == "alphaxiv" and interface == "academic":
        entry["extra_body"] = {"difficulty": 3}
    table = {interface: entry, "credentials": [member]}
    with pytest.raises(ConfigFailure) as failure:
        _resolve(_with_common_pool(name, table))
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
    table = _llm("openai", "responses")
    table["credentials"] = [member]
    data = _with_common_pool("reviewer", table)
    data["fetch_llm"] = {"providers": [{"provider": "reviewer", "model": "base"}]}
    with pytest.raises(ConfigFailure) as failure:
        _resolve(data)
    assert "providers.reviewer.credentials[0]" in failure.value.message
    assert field in failure.value.message


def test_public_service_defaults_and_optional_authentication_are_preserved() -> None:
    table = {"academic": {"enabled": True}, "credentials": [{}, {"api_key_env": "KEY_A"}]}
    keys = {"KEY_A": "academic", "KEY_C": "common"}
    provider = _resolve(_with_common_pool("semantic_scholar", table), keys).providers[0]
    anonymous, keyed = provider.credentials
    assert anonymous.api_key is None
    assert keyed.api_key is not None and keyed.api_key.reveal() == "academic"
    assert not keyed.options
    fields = ["abs", "ti"]
    data = _with_common_pool(
        "arxiv", {"academic": {"enabled": True}, "credentials": [{}], "query_fields": fields}
    )
    (credential,) = _resolve(data).providers[0].credentials
    fields.clear()
    assert credential.options["query_fields"] == ("abs", "ti")
    with pytest.raises(ConfigFailure, match="query_fields"):
        _resolve(data)


def test_every_transport_checks_defaults_and_binds_endpoint_query_keys() -> None:
    web: dict[str, object] = {"enabled": True}
    members = [{"api_key_env": "KEY_C"}, {"api_url": "https://api.you.com/mcp/free"}]
    table = {"web": web, "credentials": members}
    data = _with_common_pool("youcom", table)
    assert _resolve(data).providers[0].transport_kinds == ("rest", "free_mcp")
    web["extra_body"] = {"mcp-method": "PRIVATE"}
    with pytest.raises(ConfigFailure, match=r"providers.youcom.web.extra_body"):
        _resolve(data)

    first = {"api_key_env": "KEY_C", "fetch_api_url": "https://private.test/fetch"}
    table["credentials"] = [
        {**first, "search_api_url": "https://one.test"},
        {**first, "search_api_url": "https://two.test?ten%61nt=PRIVATE"},
    ]
    web["extra_body"] = {"tenant": "PRIVATE"}
    with pytest.raises(ConfigFailure) as failure:
        _resolve(_with_common_pool("tinyfish", table))
    assert "providers.tinyfish.web.extra_body" in failure.value.message
    assert "PRIVATE" not in failure.value.message
    web.pop("extra_body")
    provider = _resolve(_with_common_pool("tinyfish", table)).providers[0]
    policy = provider.interfaces["web"].policy
    assert policy is not None and policy.endpoint_query_keys == {"tenant"}
    assert "private.test" not in repr(provider) and "PRIVATE" not in repr(provider)


def test_unpaywall_checks_defaults_with_each_resolved_contact() -> None:
    table = {
        "resolve": {"enabled": True, "extra_body": {"custom": "test"}},
        "credentials": [{"contact_email_env": "FIRST"}, {"contact_email_env": "SECOND"}],
    }
    data = _with_common_pool("unpaywall", table)
    env = {"KEY_C": "synthetic", "FIRST": "one@example.test", "SECOND": "two@example.test"}
    first, second = _resolve(data, env).providers[0].credentials
    assert first.contact_email is not None and first.contact_email.reveal() == env["FIRST"]
    assert second.contact_email is not None and second.contact_email.reveal() == env["SECOND"]
    env["SECOND"] = "PRIVATE" * 10_000
    with pytest.raises(ConfigFailure) as failure:
        _resolve(data, env)
    assert "providers.unpaywall.resolve.extra_body" in failure.value.message
    assert "credentials[1]" in failure.value.message
    assert "PRIVATE" not in failure.value.message
    assert failure.value.__context__ is None


def test_disabled_youcom_does_not_require_a_transport() -> None:
    data = _with_common_pool("youcom", {"credentials": [{}]})
    provider = _resolve(data, _OnlyCommonKey()).providers[0]
    assert not provider.active and not provider.credentials


def test_registered_factories_receive_only_their_own_options() -> None:
    web = build_default_registry()
    academic = AcademicProviderRegistry()
    validated = Mock()
    registration = replace(
        build_default_academic_registry().require("valyu"),
        name="brightdata",
        validate_config=validated,
    )
    academic.register(registration)
    member = {"api_key_env": "KEY_C", "api_url": "https://private.test"}
    table = {
        "web": {"enabled": True},
        "academic": {"enabled": True},
        "search_zone": "search",
        "fetch_zone": "fetch",
        "credentials": [member],
    }
    resolved = resolve_providers(
        _with_common_pool("brightdata", table),
        web,
        {"KEY_C": "synthetic"},
        academic_registry=academic,
        oa_resolver_registry=build_default_oa_resolver_registry(),
    )
    (credential,) = resolved.providers[0].credentials
    validated.assert_called_once_with({"api_url": member["api_url"]}, True)
    assert credential.options_for(registration) == {"api_url": member["api_url"]}
    assert credential.options_for(web.require("brightdata")) == credential.options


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
    table = {endpoint: [{"enabled": True}], "credentials": [member]}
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
                "deepseek": {"search": [{}], "credentials": [{"api_key_env": "UNUSED"}]},
                "youcom": {"credentials": [{}]},
                "antigravity": {"instances": [{"enabled": True}]},
            }
        },
        _OnlyCommonKey(),
    )
    assert not disabled.active and not disabled.credentials and not disabled.transport_kinds
    assert not missing.active and not missing.credentials
    assert agent.agent is not None and agent.active and not agent.credentials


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
        "search": [{"enabled": True}],
        "credentials": [{"api_url": "https://PRIVATE.test", "api_key_env": "A"}],
    }
    data = {"providers": {"tavily": table}}
    with pytest.raises(ConfigFailure) as failure:
        bind_connections(data, parse_declarations(data, catalog), catalog, {"A": "PRIVATE"})
    assert "providers.tavily.credentials[0]" in failure.value.message
    assert "providers.tavily.search[0]" in failure.value.message
    assert "api_key_env" in failure.value.message
    assert "PRIVATE" not in failure.value.message
    assert failure.value.__context__ is None
