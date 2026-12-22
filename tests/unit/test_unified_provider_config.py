import tomllib

import pytest

from agent_search_gateway.errors import ConfigFailure, ErrorCode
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
        result = _resolve(data)
        (valyu,) = result.providers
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
    (provider,) = _resolve({"providers": {"linkup": table}}).providers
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
    table = {
        "credentials": [{"api_url": "https://test.example", "api_key_env": "KEY_C"}],
        interface: entry,
    }
    data: dict[str, object] = {"providers": {name: table}}
    path = f"providers.{name}.{interface}.extra_body"
    with pytest.raises(ConfigFailure) as failure:
        _resolve(data)
    assert f"{path}.{field}" in failure.value.message

    entry["extra_body"] = {field: valid}
    (provider,) = _resolve(data).providers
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
        {"valyu": {"type": "llm"}},
        {"antigravity": {"type": "llm"}},
        {"unknown": {}},
        {"unknown": {"type": "agent"}},
        {"a:b": {"type": "llm"}},
        {" ": {"type": "llm"}},
    ],
)
def test_custom_names_must_not_shadow_or_alias_builtin_providers(
    providers: dict[str, object],
) -> None:
    with pytest.raises(ConfigFailure):
        _resolve({"providers": providers})
