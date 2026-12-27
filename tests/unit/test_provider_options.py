import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import fields
from datetime import date, datetime, time
from unittest.mock import Mock

import pytest

from agent_search_gateway.contracts.options import (
    OperationPolicy,
    OptionError,
    PreparedOptions,
    compose_parameters,
    prepare_options,
    resolve_options,
    strict_json_loads,
    validate_native,
    validate_query_scalars,
)
from agent_search_gateway.contracts.requests import (
    FetchOverrides,
    URLFetchRequest,
    parse_fetch_request,
)
from agent_search_gateway.errors import InputFailure
from agent_search_gateway.fetch.options import FetchPreflight
from agent_search_gateway.runtime.bindings import BoundInstance
from agent_search_gateway.url_normalization import normalize_url
from tests.support.instance_config import declare


def test_operation_policy_has_constraints_without_a_value_layer() -> None:
    names = {field.name for field in fields(OperationPolicy)}
    assert "defaults" not in names
    assert "required_defaults" in names

    policy = OperationPolicy()
    assert prepare_options(policy, {}, {}) == PreparedOptions({}, False)
    for prepared in (
        prepare_options(policy, {"flag": False}, {}),
        prepare_options(policy, {}, {"flag": False}),
    ):
        assert prepared.values["flag"] is False
        assert prepared.private is True

    required = OperationPolicy(required_defaults=("flag",))
    with pytest.raises(OptionError, match="Missing required provider default"):
        prepare_options(required, {}, {"flag": False})
    assert prepare_options(required, {"flag": False}, {}) == PreparedOptions({"flag": False}, True)


def test_query_scalars_must_fit_the_encoded_httpx_query_limit() -> None:
    # "x=" occupies two bytes. Each percent-encoded snow character occupies nine.
    validate_query_scalars({"x": "a" * 65534})
    with pytest.raises(OptionError):
        validate_query_scalars({"x": "a" * 65535})
    with pytest.raises(OptionError):
        validate_query_scalars({"x": "雪" * 7282})
    with pytest.raises(OptionError):
        validate_query_scalars({"x": "a" * 32766, "y": "b" * 32766})
    value = {"x": "雪" * 7282}
    assert resolve_options(OperationPolicy(), {}, value) == value


def _fetch(options: object) -> URLFetchRequest:
    return parse_fetch_request({"url": "https://example.test", "focus": None, "options": options})


def test_explicit_provider_wrapper_is_consumed_once() -> None:
    fields: dict[str, object] = {"max_results": 5}
    bodies: tuple[dict[str, object], ...] = (
        fields,
        {"tavily": fields},
        {"tavily": {"tavily": fields}},
        {"exa": fields},
    )
    for body in bodies:
        assert _fetch({"tavily": {"extra_body": body}}).options == {"tavily": FetchOverrides(body)}
    with pytest.raises(InputFailure):
        _fetch({"tavily": fields})


@pytest.mark.parametrize("value", [None, [], 5, False, "private-value"])
def test_options_and_each_provider_value_must_be_objects(value: object) -> None:
    for invalid in (
        value,
        {"tavily": value},
        {"tavily": {"extra_body": value}},
        {"tavily": {"instances": {"first": value}}},
    ):
        with pytest.raises(InputFailure) as error:
            _fetch(invalid)
        assert "private" not in str(error.value)


def test_matching_wrapper_cannot_have_unknown_siblings() -> None:
    with pytest.raises(InputFailure) as error:
        _fetch({"tavily": {"extra_body": {}, "private-name": "private-value"}})
    assert "private" not in str(error.value)


@pytest.mark.parametrize("alias", [None, 2, "", " \t", "private-name\ud800"])
def test_alias_is_a_nonblank_utf8_string(alias: object) -> None:
    with pytest.raises(InputFailure) as error:
        _fetch({alias: {}})
    assert "private" not in str(error.value)


def test_normalization_excludes_the_provider_map_from_native_depth() -> None:
    fields: dict[str, object] = {"limit": 5}
    for _ in range(31):
        fields = {"nested": fields}
    extras: tuple[dict[str, object], ...] = ({}, {"exa": {}})
    for other in extras:
        expected = {name: FetchOverrides() for name in other}
        assert _fetch({**other, "tavily": {"extra_body": fields}}).options == {
            **expected,
            "tavily": FetchOverrides(fields),
        }
        with pytest.raises(InputFailure):
            _fetch({**other, "tavily": {"extra_body": {"nested": fields}}})


def test_only_a_canonical_provider_map_is_valid() -> None:
    labels = ["original"]
    shared: dict[str, object] = {"labels": labels}
    supplied = {"tavily": {"extra_body": shared}, "exa": {"extra_body": shared}, "foreign": {}}
    options = _fetch(supplied).options
    assert options == {
        "tavily": FetchOverrides(shared),
        "exa": FetchOverrides(shared),
        "foreign": FetchOverrides(),
    }
    assert _fetch({}).options == {}
    labels.clear()
    body = options["tavily"].extra_body
    assert body == {"labels": ["original"]}
    body.clear()
    assert options["exa"].extra_body == {"labels": ["original"]}
    with pytest.raises(InputFailure):
        _fetch({"temperature": 0.2})


@pytest.mark.parametrize("alias", ["private-name", "Tavily", " tavily "])
def test_target_check_rejects_unselected_alias_even_when_empty(alias: str) -> None:
    options = _fetch({"tavily": {"extra_body": {"limit": 5}}, alias: {}}).options
    providers = declare(
        {
            "providers": {
                "tavily": {
                    "instances": [
                        {
                            "name": "extract",
                            "interface": "fetch",
                            "endpoint": "extract",
                            "enabled": True,
                        }
                    ]
                },
                "exa": {
                    "instances": [
                        {
                            "name": "contents",
                            "interface": "fetch",
                            "endpoint": "contents",
                            "enabled": True,
                        }
                    ]
                },
            }
        }
    )
    view = {
        item.key: BoundInstance(item, Mock())
        for provider in providers
        for item in provider.instances
    }
    with pytest.raises(InputFailure, match="^Invalid provider options$"):
        FetchPreflight(view).prepare_fetch_options(
            options, url=normalize_url("https://example.test")
        )
    assert options == {"tavily": FetchOverrides({"limit": 5}), alias: FetchOverrides()}


def test_target_check_allows_partial_overrides_without_changing_selection() -> None:
    first, second = declare(
        {
            "providers": {
                name: {
                    "type": "llm",
                    "instances": [
                        {
                            "protocol": "openai",
                            "endpoint": "responses",
                            "interface": "fetch",
                            "name": instance,
                            "enabled": True,
                            "model": "reader",
                        }
                        for instance in instances
                    ],
                }
                for name, instances in (("first", ["a", "b"]), ("second", ["a"]))
            }
        }
    )
    view = {
        item.key: BoundInstance(item, Mock())
        for item in (first.instances[0], second.instances[0], first.instances[1])
    }
    url = normalize_url("https://example.test")
    options = _fetch({"second": {"extra_body": {"limit": 5}}}).options
    prepared = FetchPreflight(view).prepare_fetch_options(options, url=url)
    assert list(prepared) == list(view)
    assert [key.provider for key in view] == ["first", "second", "first"]
    assert [item.values for item in prepared.values()] == [{}, {"limit": 5}, {}]
    assert options == {"second": FetchOverrides({"limit": 5})}
    assert FetchPreflight({}).prepare_fetch_options({}, url=url) == {}
    with pytest.raises(InputFailure):
        FetchPreflight({}).prepare_fetch_options(options, url=url)


def test_nested_override_retains_sibling_and_replaces_array() -> None:
    policy = OperationPolicy()
    configured = {"tuning": {"age": 3600, "labels": ["default"]}}
    override: dict[str, object] = {"tuning": {"labels": []}}

    for _ in range(2):
        result = resolve_options(policy, configured, override)
        assert result == {"tuning": {"age": 3600, "labels": []}}
        tuning = result["tuning"]
        assert isinstance(tuning, dict)
        assert type(tuning["age"]) is int
        assert isinstance(tuning["labels"], list)
        tuning["age"] = 42
        tuning["labels"].append("mutated")


def test_empty_and_omitted_objects_preserve_siblings() -> None:
    policy = OperationPolicy()
    configured = {"tuning": {"age": 600}}
    assert resolve_options(policy, {}, {}) == {}
    assert resolve_options(policy, configured, {}) == configured
    assert resolve_options(policy, {"tuning": {"age": 700}}, {"tuning": {}}) == {
        "tuning": {"age": 700}
    }
    assert resolve_options(policy, configured, {"extra": {}}) == {**configured, "extra": {}}
    assert resolve_options(OperationPolicy(), {}, {"tuning": {"age": 800}}) == {
        "tuning": {"age": 800}
    }


def test_value_replacements_preserve_types_and_literal_null() -> None:
    policy = OperationPolicy()
    source = {
        "switch": {"key": 1},
        "count": False,
        "remove": {"child": "original"},
        "items": [{"id": 42}, {"id": 2}],
    }
    assert resolve_options(policy, {"switch": False}, {"switch": {"key": 1}}) == {
        "switch": {"key": 1}
    }
    updates = {"count": 0, "active": False, "note": "", "remove": None, "items": [{"id": 3}]}
    result = resolve_options(policy, source, updates)
    assert result == {
        "switch": {"key": 1},
        "count": 0,
        "active": False,
        "note": "",
        "remove": None,
        "items": [{"id": 3}],
    }
    assert type(result["count"]) is int
    assert result["active"] is False
    assert resolve_options(policy, source, {"switch": "new"})["switch"] == "new"


def test_concurrent_resolutions_own_each_nested_container() -> None:
    shared: list[dict[str, list[str]]] = [{"items": []}]
    policy = OperationPolicy()
    configured = {"other": shared, "configured": shared}
    override = {"override": shared}

    def prepare(label: str) -> dict[str, object]:
        result = resolve_options(policy, configured, override)
        for key, records in result.items():
            assert isinstance(records, list)
            records[0]["items"].append(f"{label}-{key}")
        return result

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(prepare, ("first", "second"))
    assert shared == [{"items": []}]
    for label, result in (("first", first), ("second", second)):
        assert result == {
            "other": [{"items": [f"{label}-other"]}],
            "configured": [{"items": [f"{label}-configured"]}],
            "override": [{"items": [f"{label}-override"]}],
        }


def test_override_cannot_repair_invalid_config() -> None:
    def require_query_scalar(fields: dict[str, object]) -> None:
        if "limit" in fields and type(fields["limit"]) is not int:
            raise OptionError("Expected an integer")

    policy = OperationPolicy(validate=require_query_scalar)
    with pytest.raises(OptionError):
        resolve_options(policy, {"limit": None}, {"limit": 10})
    with pytest.raises(OptionError):
        resolve_options(policy, {"limit": 10}, {"limit": None})
    assert resolve_options(policy, {"limit": 10}, {"limit": 15}) == {"limit": 15}


@pytest.mark.parametrize(
    "value",
    [{"fixed": True}, {"fixed": {"nested": 2}}, None, ["item"], 0],
    ids=["equal", "subtree", "null", "array", "scalar"],
)
def test_protected_path_reserves_subtree_and_requires_object_ancestors(value: object) -> None:
    policy = OperationPolicy(protected=(("tuning", "fixed"),))
    with pytest.raises(OptionError):
        resolve_options(policy, {}, {"tuning": value})
    with pytest.raises(OptionError):
        resolve_options(policy, {"tuning": value}, {"tuning": {"sibling": 1}})


def test_protection_preserves_spelling_and_allows_only_unrelated_paths() -> None:
    policy = OperationPolicy(
        protected=(("query",), ("targetQuery",), ("tuning", "fixed"), ("callback",))
    )
    fields = {
        "details": {"query": 1},
        "Query": "distinct casing",
        "tuning": {"timeout_seconds": 2},
        "tuning.fixed": "literal",
        "question": "${UNEXPANDED}",
        "unknown": ["@file"],
    }
    assert resolve_options(policy, {}, fields) == fields
    for key in ("query", "targetQuery", "callback"):
        with pytest.raises(OptionError):
            resolve_options(policy, {}, {key: "private-value"})
    dotted = OperationPolicy(protected=(("tuning.fixed",),))
    with pytest.raises(OptionError):
        resolve_options(dotted, {}, fields)


def test_validator_sees_independent_configured_and_effective_fields() -> None:
    seen: list[dict[str, object]] = []

    def validate(fields: dict[str, object]) -> None:
        if type(fields["enabled_feature"]) is not bool:
            raise OptionError("Expected a boolean")
        seen.append(fields)

    policy = OperationPolicy(validate=validate)
    configured = {"enabled_feature": True}
    override = {"enabled_feature": False}
    assert resolve_options(policy, configured, override) == override
    assert seen == [{"enabled_feature": True}, {"enabled_feature": False}]
    assert configured == {"enabled_feature": True}


def test_validator_mutations_are_rechecked() -> None:
    def invalid(fields: dict[str, object]) -> None:
        fields["nested"] = {"key": float("inf")}

    with pytest.raises(OptionError):
        resolve_options(OperationPolicy(validate=invalid), {}, {})

    def colliding(fields: dict[str, object]) -> None:
        fields["fixed"] = 1

    with pytest.raises(OptionError):
        resolve_options(OperationPolicy(protected=(("fixed",),), validate=colliding), {}, {})


@pytest.mark.parametrize(
    "name",
    [
        "api_key",
        "ApiKey",
        "X-API-Key",
        "X-Subscription-Token",
        "x-goog-api-key",
        "SGAI-APIKEY",
        "token",
        "access.Token",
        "X-Auth-Token",
        "x_accessToken",
        "ID_TOKEN",
        "session-token",
        "JWT",
        "accessSecret",
        "authORIZATION",
        "ApiKeyEnv",
        "credential",
        "contact-email_env",
        "MAILTO",
        "api.Endpoint",
        "base_url",
        "search_api_url",
        "Fetch-API.Url",
        "use-Proxy",
        "HTTP_PROXY",
        "allProxy",
        "NO_PROXY",
        "trust_env",
        "proxyUsername",
        "PROXY-password",
        "proxy_auth",
        "cookies",
        "X_API_TOKEN",
        "requestHeaders",
        "headers",
        "env",
    ],
)
def test_restricted_names_are_checked_at_root_and_inside_array_members(name: str) -> None:
    with pytest.raises(OptionError):
        resolve_options(OperationPolicy(), {name: "private-value"}, {})
    with pytest.raises(OptionError):
        resolve_options(OperationPolicy(), {}, {name: "private-value"})
    fields = {"private-fields": [[{name: "private-value"}]]}
    with pytest.raises(OptionError) as error:
        resolve_options(OperationPolicy(), fields, {"private-fields": []})
    assert "private" not in str(error.value)
    with pytest.raises(OptionError):
        resolve_options(OperationPolicy(), {}, fields)


@pytest.mark.parametrize(
    "name",
    [
        "credential_strategy",
        "providerStrategy",
        "provider",
        "enable_search",
        "max-concurrency",
        "rate_limits",
        "quota",
        "retry",
        "request_timeout_seconds",
        "min_interval_seconds",
    ],
)
def test_gateway_controls_cannot_become_native_fields(name: str) -> None:
    with pytest.raises(OptionError):
        resolve_options(OperationPolicy(), {name: True}, {})
    with pytest.raises(OptionError):
        resolve_options(OperationPolicy(), {}, {name: True})


@pytest.mark.parametrize(
    "name", ["fetch_order", "Input-Limits", "llmRequestBodyBytes", "AGENT.prompt_bytes"]
)
def test_gateway_order_and_input_limits_are_reserved_only_at_root(name: str) -> None:
    policy = OperationPolicy()
    fields = {name: 1}
    with pytest.raises(OptionError):
        resolve_options(policy, fields, {})
    with pytest.raises(OptionError):
        resolve_options(policy, {}, fields)
    nested = {"tuning": [fields]}
    assert resolve_options(policy, nested, {}) == nested
    assert resolve_options(policy, {}, nested) == nested


def test_restricted_spelling_checks_do_not_ban_substrings_or_rewrite_keys() -> None:
    fields = {
        "max_tokens": 20,
        "tuning": {"timeout_seconds": 15, "strategy": "fast", "enabled": True},
        "profile.headers": "literal",
        "header_summary": True,
        "apiKeyCount": 4,
        "proxy_region": "region",
        "search_api_url_hint": "literal",
        "continuation_token": "next",
        "proxy_username_hint": "literal",
        "fetch_policy": {"disable_cache_fallback": False},
    }
    assert resolve_options(OperationPolicy(), {}, fields) == fields


@pytest.mark.parametrize(
    "native",
    [
        {"private-name": "private-value"},
        {"private-name": {"child": []}},
        {"outer": {"fixed": 2}},
        {"outer": None},
        {"outer": []},
    ],
    ids=["equal", "subtree", "leaf", "null", "array"],
)
def test_composition_rejects_undeclared_collisions_before_send(native: dict[str, object]) -> None:
    core = {"private-name": "private-value", "outer": {"fixed": 1}}
    effective = resolve_options(OperationPolicy(), {}, native)
    sent: list[dict[str, object]] = []
    with pytest.raises(RuntimeError, match="^Provider parameter collision$"):
        sent.append(compose_parameters(core, effective))
    assert not sent


def test_composition_preserves_shared_parents_and_copies_both_trees() -> None:
    core = {"query": ["core"], "outer": {"fixed": True}}
    native = {"outer": {"filters": [{"new": "option"}]}}
    for _ in range(2):
        result = compose_parameters(core, native)
        assert result == {
            "query": ["core"],
            "outer": {"fixed": True, "filters": [{"new": "option"}]},
        }
        query, outer = result["query"], result["outer"]
        assert isinstance(query, list) and isinstance(outer, dict)
        query.append("modified")
        outer["fixed"] = False
        outer["filters"][0].clear()


@pytest.mark.parametrize(
    "value",
    [
        "NaN",
        "Infinity",
        "-Infinity",
        "-1e999",
        r'"\ud800"',
        r'{"\udfff":true}',
        r'[{"same":0,"s\u0061me":1}]',
        '{"providers":{"alias":[{"extra_body":{"child":{"same":0,"same":1}}}]}}',
        r'{"providers":{"alias":[{"extra_body":{"child":{"same":0,"s\u0061me":1}}}]}}',
        '"unterminated',
        "[" * 10_000 + "]" * 10_000,
    ],
    ids=[
        "nan",
        "inf",
        "negative-inf",
        "overflow",
        "surrogate",
        "key",
        "duplicate",
        "search-native-duplicate",
        "search-native-escaped-duplicate",
        "syntax",
        "depth",
    ],
)
def test_strict_json_errors_do_not_expose_input_or_parser_errors(value: str) -> None:
    with pytest.raises(OptionError) as error:
        strict_json_loads('{"private-key":["private-value",' + value + "]}")
    assert "private" not in str(error.value)
    assert error.value.__context__ is None


def test_strict_json_rejects_excessive_integer_digits() -> None:
    limit = sys.get_int_max_str_digits()
    if not limit:
        pytest.skip("No interpreter integer digit limit")
    with pytest.raises(OptionError):
        strict_json_loads("9" * (limit + 1))


def test_strict_json_preserves_valid_text_and_numbers() -> None:
    assert strict_json_loads(r'{"n":-3.25e2,"array":["\ud83d\ude00",true,0,null]}') == {
        "n": -325.0,
        "array": ["😀", True, 0, None],
    }


def test_native_object_preserves_types_and_owns_each_container() -> None:
    scalars = [False, True, 1, 2.25, "0", "", None, "☕"]
    nested = {"values": scalars}
    source = {" key ": [nested], "other": nested}
    result = validate_native(source)
    assert result == source
    scalars.clear()
    nested.clear()
    source.clear()
    first = result[" key "]
    assert isinstance(first, list)
    values = first[0]["values"]
    assert values == [False, True, 1, 2.25, "0", "", None, "☕"]
    assert values[0] is False and values[1] is True
    assert type(values[2]) is int
    values.append("more")
    assert result["other"] == {"values": [False, True, 1, 2.25, "0", "", None, "☕"]}


@pytest.mark.parametrize("value", [None, [], 0, False, "object"])
def test_native_requires_an_object(value: object) -> None:
    with pytest.raises(OptionError):
        validate_native(value)


@pytest.mark.parametrize("key", [None, False, 2, "", " \t\u2002", "private-key\ud800"])
def test_native_requires_nonblank_utf8_string_keys(key: object) -> None:
    with pytest.raises(OptionError) as error:
        validate_native({"items": [{key: "private-value"}]})
    assert "private" not in str(error.value)
    assert error.value.__context__ is None


@pytest.mark.parametrize(
    "value",
    [
        "private-value\ud800",
        float("nan"),
        float("inf"),
        float("-inf"),
        date(2026, 1, 2),
        datetime(2026, 1, 2, 12, 30),
        time(12, 30),
        ("private-value",),
        b"private-value",
    ],
)
def test_native_rejects_non_json_values(value: object) -> None:
    with pytest.raises(OptionError) as error:
        validate_native({"items": [{"private-key": value}]})
    assert "private" not in str(error.value)
    assert error.value.__context__ is None


def test_native_rejects_integers_the_serializer_cannot_encode() -> None:
    limit = sys.get_int_max_str_digits()
    if not limit:
        pytest.skip("No interpreter integer digit limit")
    with pytest.raises(OptionError) as error:
        validate_native({"large": [10**limit]})
    assert error.value.__context__ is None


@pytest.mark.parametrize("levels", [31, 32, 33])
def test_native_depth_counts_mixed_containers_without_transport_wrappers(levels: int) -> None:
    native: object = 0
    for level in range(levels, 0, -1):
        native = {"child": native} if level % 2 else [native]
    frame = strict_json_loads(json.dumps({"options": {"alias": {"extra_body": native}}}))
    assert isinstance(frame, dict)
    received = frame["options"]["alias"]["extra_body"]
    if levels == 33:
        with pytest.raises(OptionError):
            validate_native(received)
    else:
        assert validate_native(received) == native


def test_native_rejects_a_cycle_before_exhausting_the_stack() -> None:
    cycle: list[object] = []
    cycle.append(cycle)
    with pytest.raises(OptionError):
        validate_native({"items": cycle})
