import tomllib

import pytest

from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.models import AgentInvocation, LLMInvocation
from agent_search_gateway.provider_config import ProviderSet, resolve_providers
from agent_search_gateway.providers.academic.defaults import (
    build_default_academic_registry,
    build_default_oa_resolver_registry,
)
from agent_search_gateway.providers.defaults import build_default_registry


def _resolve(data: dict[str, object]) -> ProviderSet:
    return resolve_providers(
        data,
        build_default_registry(),
        {"KEY_C": "synthetic"},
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


def _with_common_pool(name: str, table: dict[str, object]) -> dict[str, object]:
    return {
        "providers": {
            name: table,
            "common": _llm("openai", "responses"),
        },
        "fetch_llm": {"providers": [{"provider": "common", "model": "base"}]},
    }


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
