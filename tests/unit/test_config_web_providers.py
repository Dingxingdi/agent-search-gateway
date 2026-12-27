from collections import UserDict, UserString
from dataclasses import replace
from typing import Literal, Never

import pytest

from agent_search_gateway.contracts.instances import (
    EndpointDefinition,
    InstanceKey,
    ProviderDefinition,
)
from agent_search_gateway.contracts.options import OptionError, resolve_options
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.observability import SecretValue
from agent_search_gateway.providers.native.registry import builtin_definitions
from tests.support.endpoint_cases import ENDPOINT_CASES
from tests.support.instance_config import native
from tests.support.native_config import resolve_with_postprocessor

_SEARCH = {
    case.provider: case.endpoint for case in reversed(ENDPOINT_CASES) if "web" in case.interfaces
}
_FETCH = {case.provider: case.endpoint for case in ENDPOINT_CASES if "fetch" in case.interfaces}
_WEB_PROVIDERS = sorted(_SEARCH.keys() | _FETCH.keys())


def _unsupported_field(provider: str, field: str | None = None) -> str:
    if field is None:
        return f"providers.{provider} contains an unknown config key"
    return f"providers.{provider}.{field} is not supported"


def test_native_declaration_linkup_only_requires_depth_for_enabled_search() -> None:
    assert not native("linkup", "search", name="search", interface="web", enabled=False).active
    assert native("linkup", "fetch", name="fetch", interface="fetch", enabled=True).active
    with pytest.raises(ConfigFailure, match=r"instances\[0\]\.extra_body\.depth"):
        native("linkup", "search", name="search", interface="web", enabled=True)
    assert native(
        "linkup",
        "search",
        name="search",
        interface="web",
        enabled=True,
        extra_body={"depth": "deep"},
    ).active
    with pytest.raises(ConfigFailure):
        native(
            "linkup",
            "search",
            name="search",
            interface="web",
            enabled=False,
            extra_body={"depth": False},
        )


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("enabled", 1),
        ("name", " "),
        ("name", 17),
        ("interface", []),
        ("interface", "fetch"),
        ("credentials", []),
        ("api_key_env", "private_env"),
        ("model", "private_model"),
        ("private_unknown", True),
    ],
)
def test_native_declaration_rejects_invalid_disabled_fields(key: str, value: object) -> None:
    with pytest.raises(ConfigFailure) as caught:
        native(
            "tavily",
            "search",
            **{"name": "search", "interface": "web", "enabled": False, key: value},
        )
    assert "providers.tavily.instances[0]" in str(caught.value)
    assert "private" not in str(caught.value)


def test_enabled_linkup_requires_explicit_search_depth() -> None:
    registry = builtin_definitions()
    table = {
        "instances": [
            {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
            {"name": "fetch", "interface": "fetch", "endpoint": "fetch", "enabled": True},
        ],
        "credentials": [{"api_key_env": "KEY", "api_url": "https://linkup.example/?id=1"}],
    }
    data = {"providers": {"linkup": table}}
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(data, {"KEY": "fixture"}, catalog=registry)
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "providers.linkup.instances[0].extra_body.depth is required" in str(caught.value)

    rows = table["instances"]
    assert isinstance(rows, list)
    rows[0]["enabled"] = False
    [provider, _] = resolve_with_postprocessor(data, {"KEY": "fixture"}, catalog=registry).providers
    assert [(i.interface, i.defaults) for i in provider.instances if i.enabled] == [("fetch", {})]


@pytest.mark.parametrize("enabled", [False, True])
def test_linkup_rejects_invalid_configured_depth_without_exposing_it(enabled: bool) -> None:
    table = {
        "instances": [
            {
                "name": "search",
                "interface": "web",
                "endpoint": "search",
                "enabled": enabled,
                "extra_body": {"depth": "invalid-private-depth"},
            }
        ],
        "credentials": [{"api_key_env": "KEY", "api_url": "https://linkup.example/"}],
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {"providers": {"linkup": table}},
            {"KEY": "fixture"},
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "providers.linkup.instances[0].extra_body" in str(caught.value)
    assert "invalid-private-depth" not in str(caught.value)


def test_fetch_only_endpoint_query_check_does_not_require_search_default() -> None:
    registration = builtin_definitions()["linkup"]
    binding = registration.endpoints["search"].bindings["web"]
    assert binding.policy is not None
    search = replace(binding.policy, query_paths=((),))
    endpoint = EndpointDefinition.single("web", replace(binding, policy=search))
    registry = {
        "custom": replace(
            registration, name="custom", endpoints={**registration.endpoints, "search": endpoint}
        )
    }
    table = {
        "instances": [
            {"name": "fetch", "interface": "fetch", "endpoint": "fetch"},
            {
                "name": "search",
                "endpoint": "search",
                "interface": "web",
                "enabled": False,
                "extra_body": {},
            },
        ],
        "credentials": [{"api_key_env": "KEY", "api_url": "https://custom.example/?id=1"}],
    }
    data = {"providers": {"custom": table}}
    [provider, _] = resolve_with_postprocessor(data, {"KEY": "fixture"}, catalog=registry).providers
    assert [(i.interface, i.defaults) for i in provider.instances if i.enabled] == [("fetch", {})]

    rows = table["instances"]
    assert isinstance(rows, list)
    rows[1]["enabled"] = True
    with pytest.raises(ConfigFailure, match=r"providers.custom.instances\[1\].extra_body.depth"):
        resolve_with_postprocessor(data, {"KEY": "fixture"}, catalog=registry)


@pytest.mark.parametrize("capacity", [None, 2])
@pytest.mark.parametrize("raw_windows", [None, [], [{"requests": 4, "period_seconds": 1.5}]])
@pytest.mark.parametrize("interval", [None, 0.25])
def test_credential_limits_are_independently_optional(
    capacity: int | None,
    raw_windows: list[dict[str, object]] | None,
    interval: float | None,
) -> None:
    from agent_search_gateway.config.validation import _resolve_credential_limits

    table: dict[str, object] = {}
    if capacity is not None:
        table["max_concurrency"] = capacity
    if raw_windows is not None:
        table["rate_limits"] = raw_windows
    if interval is not None:
        table["min_interval_seconds"] = interval

    actual_capacity, policy = _resolve_credential_limits(table, "providers.dual.credentials[1]")
    assert actual_capacity == capacity
    assert tuple((w.requests, w.period_seconds) for w in policy.windows) == (
        ((4, 1.5),) if raw_windows else ()
    )
    assert policy.min_interval_seconds == interval


@pytest.mark.parametrize(
    ("field", "value", "error_field"),
    [
        *(("max_concurrency", v, "max_concurrency") for v in (None, 0, -1, True, 1.5, "2")),
        *(
            ("min_interval_seconds", v, "min_interval_seconds")
            for v in (None, 0, -1, True, float("inf"), float("nan"), "synthetic-secret")
        ),
        ("rate_limits", None, "rate_limits"),
        ("rate_limits", {}, "rate_limits"),
        ("rate_limits", (), "rate_limits"),
        ("rate_limits", "https://private.invalid", "rate_limits"),
        ("rate_limits", [False], "rate_limits[0]"),
        ("rate_limits", [{"period_seconds": 1}], "rate_limits[0].requests"),
        ("rate_limits", [{"requests": 1}], "rate_limits[0].period_seconds"),
        ("rate_limits", [{"synthetic-secret": 1}], "rate_limits[0]"),
        *(
            ("rate_limits", [{"requests": v, "period_seconds": 1}], "rate_limits[0].requests")
            for v in (0, -1, True, 1.5)
        ),
        *(
            ("rate_limits", [{"requests": 1, "period_seconds": v}], "rate_limits[0].period_seconds")
            for v in (0, -1, True, float("inf"), float("nan"))
        ),
    ],
)
def test_invalid_explicit_limits_report_field_path(
    field: str, value: object, error_field: str
) -> None:
    from agent_search_gateway.config.validation import _resolve_credential_limits

    label = "providers.dual.credentials[1]"
    with pytest.raises(ConfigFailure) as caught:
        _resolve_credential_limits({field: value}, label)
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    message = str(caught.value)
    assert f"{label}.{error_field}" in message
    assert "synthetic-secret" not in message
    assert "private.invalid" not in message


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ({}, "round_robin"),
        ({"credential_strategy": "round_robin"}, "round_robin"),
        ({"credential_strategy": "fill_first"}, "fill_first"),
        ({"credential_strategy": "fill_out"}, None),
        ({"credential_strategy": "https://private.invalid/key"}, None),
        ({"credential_strategy": UserString("fill_first")}, None),
        ({"credential_strategy": True}, None),
        ({"credential_strategy": []}, None),
        ({"credential_strategy": None}, None),
    ],
)
def test_credential_strategy_defaults_and_rejects_invalid_values(
    table: dict[str, object], expected: str | None
) -> None:
    from agent_search_gateway.config.connections import _resolve_credential_strategy

    label = "providers.dual"
    if expected is None:
        with pytest.raises(ConfigFailure) as caught:
            _resolve_credential_strategy(table, label)
        assert caught.value.code is ErrorCode.CONFIG_ERROR
        assert f"{label}.credential_strategy" in str(caught.value)
        assert "private.invalid" not in str(caught.value)
    else:
        assert _resolve_credential_strategy(table, label) == expected


def test_resolved_credential_snapshots_read_only_options_and_hides_sensitive_values() -> None:
    from dataclasses import FrozenInstanceError

    from agent_search_gateway.config.connections import ResolvedCredential
    from agent_search_gateway.credentials.rate_limit import ResolvedRatePolicy

    endpoint = "https://private.invalid/endpoint"
    options: dict[str, object] = {"base_url": endpoint}
    key = SecretValue("synthetic-api-key")
    email = SecretValue("contact@example.invalid")
    credential = ResolvedCredential(
        options=options,
        api_key_env="TEST_KEY",
        api_key=key,
        contact_email_env="TEST_EMAIL",
        contact_email=email,
    )
    options.clear()
    assert credential.options == {"base_url": endpoint}
    with pytest.raises(TypeError):
        credential.options["base_url"] = ""
    with pytest.raises(FrozenInstanceError):
        credential.max_concurrency = 3  # type: ignore[misc]
    assert not hasattr(credential, "__dict__")
    assert credential.max_concurrency is None
    assert credential.rate_policy == ResolvedRatePolicy()
    assert (credential.api_key_env, credential.api_key) == ("TEST_KEY", key)
    assert (credential.contact_email_env, credential.contact_email) == ("TEST_EMAIL", email)
    for sensitive in (endpoint, key.reveal(), email.reveal()):
        assert sensitive not in repr(credential)


@pytest.mark.parametrize("name", ["tavily", "zenrows", "decodo", "deepseek"])
def test_web_credentials_preserve_order_and_validate_every_member(name: str) -> None:
    members = [
        {"api_url": "https://one.example", "api_key_env": "ONE"},
        {"api_url": "https://two.example", "api_key_env": "TWO"},
    ]
    data = {
        "providers": {
            name: {
                "instances": [
                    {
                        "endpoint": _SEARCH[name],
                        "name": _SEARCH[name],
                        "enabled": True,
                        "interface": "web",
                    }
                ],
                "credentials": members,
            }
        }
    }
    registry = builtin_definitions()
    [provider, _] = resolve_with_postprocessor(
        data, {"ONE": "a", "TWO": "b"}, catalog=registry
    ).providers
    assert [(c.options, c.api_key_env) for c in provider.credentials] == [
        ({"api_url": "https://one.example"}, "ONE"),
        ({"api_url": "https://two.example"}, "TWO"),
    ]
    assert [c.api_key.reveal() for c in provider.credentials if c.api_key] == ["a", "b"]
    assert all(set(member.options) == {"api_url"} for member in provider.credentials)
    with pytest.raises(ConfigFailure, match=rf"{name}\.credentials\[1\]"):
        resolve_with_postprocessor(data, {"ONE": "a"}, catalog=registry)


@pytest.mark.parametrize(
    "order",
    [
        None,
        [],
        [{"provider": "exa"}, {"provider": "jina"}],
        [{"provider": "jina"}],
        [{"provider": "zenrows"}, {"provider": "exa"}],
    ],
)
def test_fetch_order_prioritizes_then_appends_enabled_providers(
    order: list[dict[str, str]] | None,
) -> None:
    web: dict[str, object] = {
        "exa": {
            "instances": [
                {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
                {"name": "contents", "interface": "fetch", "endpoint": "contents", "enabled": True},
            ],
            "credentials": [{"api_url": "https://exa.test", "api_key_env": "KEY"}],
        },
        "jina": {
            "instances": [
                {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True}
            ],
            "credentials": [{"api_url": "https://jina.test"}],
        },
        "zenrows": {
            "instances": [
                {"name": "scrape", "interface": "fetch", "endpoint": "scrape", "enabled": False}
            ]
        },
    }
    fetch = {} if order is None else {"order": order}
    group = resolve_with_postprocessor(
        {"providers": web, "fetch": fetch},
        {"KEY": "x"},
    )
    jina = InstanceKey("jina", "reader")
    exa = InstanceKey("exa", "contents")
    assert group.fetch_order == ((jina, exa) if order == [{"provider": "jina"}] else (exa, jina))
    assert [
        p.name
        for p in group.providers
        if any(i.enabled and i.interface == "web" for i in p.instances)
    ] == ["exa"]
    assert [
        p.name
        for p in group.providers
        if any(i.enabled and i.interface == "fetch" for i in p.instances)
    ] == ["exa", "jina"]


@pytest.mark.parametrize(
    "order",
    [
        [{"provider": "jina"}, {"provider": "jina"}],
        [{"provider": "unknown"}],
        [{"provider": "brave"}],
        ["jina", "jina"],
        ["unknown"],
        ["brave"],
        [1],
        "jina",
        {},
    ],
)
def test_fetch_order_rejects_invalid_entries(order: object) -> None:
    with pytest.raises(ConfigFailure, match="fetch.order"):
        resolve_with_postprocessor(
            {"fetch": {"order": order}},
            {},
        )


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("tavily", "api_url"),
        ("tavily", "api_key_env"),
        ("tavily", "max_concurrency"),
        ("tavily", "rate_limits"),
        ("tavily", "min_interval_seconds"),
        ("tinyfish", "search_api_url"),
        ("tinyfish", "fetch_api_url"),
        ("apify", "search_api_url"),
        ("apify", "fetch_api_url"),
        ("disabled_custom", "api_url"),
    ],
)
def test_legacy_fields_require_migration(name: str, field: str, enabled: bool, mixed: bool) -> None:
    endpoint = "search" if name == "disabled_custom" else _SEARCH[name]
    provider: dict[str, object] = {
        "instances": [
            {"name": endpoint, "endpoint": endpoint, "interface": "web", "enabled": enabled}
        ],
        field: "synthetic-private-value",
    }
    if mixed:
        provider["credentials"] = [{"api_key_env": "KEY"}]
    with pytest.raises(ConfigFailure) as error:
        resolve_with_postprocessor(
            {"providers": {name: provider}},
            {},
            catalog=_catalog() if name == "disabled_custom" else builtin_definitions(),
        )
    assert f"providers.{name}.{field}" in str(error.value)
    assert "credentials" in str(error.value)
    assert "synthetic-private-value" not in str(error.value)


def test_legacy_default_max_concurrency_requires_migration() -> None:
    with pytest.raises(ConfigFailure, match=r"default_max_concurrency.*credentials"):
        resolve_with_postprocessor(
            {"providers": {"default_max_concurrency": 3}}, {}, catalog=_catalog()
        )


@pytest.mark.parametrize(
    ("table", "expected"),
    [
        ({}, "round_robin"),
        ({"credential_strategy": "round_robin"}, "round_robin"),
        ({"credential_strategy": "fill_first"}, "fill_first"),
        ({"credential_strategy": "fill_out"}, None),
        ({"credential_strategy": "https://private.invalid/key"}, None),
        ({"credential_strategy": UserString("fill_first")}, None),
        ({"credential_strategy": True}, None),
        ({"credential_strategy": []}, None),
        ({"credential_strategy": None}, None),
    ],
)
@pytest.mark.parametrize("name", ["jina", "zenrows", "decodo", "deepseek"])
def test_web_credential_strategy(name: str, table: dict[str, object], expected: str | None) -> None:
    member = {"api_url": "https://example.test"}
    if name != "jina":
        member["api_key_env"] = "KEY"
    config = {
        "providers": {
            name: {
                "instances": [
                    {
                        "endpoint": _FETCH[name],
                        "interface": "fetch",
                        "name": _FETCH[name],
                        "enabled": True,
                    }
                ],
                "credentials": [member],
                **table,
            }
        }
    }
    environment = {"KEY": "fixture"}
    if expected is None:
        with pytest.raises(ConfigFailure, match=rf"providers\.{name}\.credential_strategy"):
            resolve_with_postprocessor(
                config,
                environment,
            )
    else:
        [provider, _] = resolve_with_postprocessor(
            config,
            environment,
        ).providers
        assert provider.credential_strategy == expected


def test_brightdata_credentials_override_only_their_own_zones() -> None:
    table = {
        "instances": [
            {"name": "request", "endpoint": "request", "interface": "fetch", "enabled": True}
        ],
        "search_zone": "shared-search",
        "fetch_zone": "shared-fetch",
        "credentials": [
            {"api_url": "https://bright.test", "api_key_env": "KEY", "fetch_zone": "first"},
            {"api_url": "https://bright.test", "api_key_env": "KEY", "search_zone": "second"},
        ],
    }
    [provider, _] = resolve_with_postprocessor(
        {"providers": {"brightdata": table}},
        {"KEY": "x"},
    ).providers
    assert table["search_zone"] == "shared-search" and table["fetch_zone"] == "shared-fetch"
    assert [c.options for c in provider.credentials] == [
        {"api_url": "https://bright.test", "search_zone": "shared-search", "fetch_zone": "first"},
        {"api_url": "https://bright.test", "search_zone": "second", "fetch_zone": "shared-fetch"},
    ]


@pytest.mark.parametrize(
    ("member", "reason"),
    [
        ({"api_url": "https://ydc-index.io"}, "REST requires an API key"),
        (
            {"api_url": "https://api.you.com/mcp/free", "api_key_env": "KEY"},
            "does not accept an API key",
        ),
    ],
)
def test_youcom_credentials_validate_each_endpoint_and_key_pair(
    member: dict[str, str], reason: str
) -> None:
    rest = {"api_url": "https://ydc-index.io", "api_key_env": "KEY"}
    free = {"api_url": "https://api.you.com/mcp/free"}
    members = [rest, free]
    config = {
        "providers": {
            "youcom": {
                "instances": [
                    {
                        "name": "contents",
                        "interface": "fetch",
                        "endpoint": "contents",
                        "enabled": True,
                    }
                ],
                "credentials": members,
            }
        }
    }
    registry = builtin_definitions()
    [provider, _] = resolve_with_postprocessor(config, {"KEY": "x"}, catalog=registry).providers
    assert [c.api_key is not None for c in provider.credentials] == [True, False]
    members.append(member)
    with pytest.raises(ConfigFailure) as error:
        resolve_with_postprocessor(config, {"KEY": "x"}, catalog=registry)
    assert "providers.youcom.credentials[2]" in str(error.value)
    assert reason in str(error.value)


@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("tavily", "api_url"),
        ("tinyfish", "search_api_url"),
        ("tinyfish", "fetch_api_url"),
        ("brightdata", "search_zone"),
        ("brightdata", "fetch_zone"),
        ("zenrows", "api_url"),
        ("decodo", "api_url"),
        ("deepseek", "api_url"),
    ],
)
@pytest.mark.parametrize("value", [None, 42, "", "   ", {"private.invalid": 1}])
def test_web_credentials_validate_explicit_endpoint_and_zone_types(
    name: str, field: str, value: object
) -> None:
    valid = {"api_key_env": "KEY", "api_url": "https://example.test"}
    if name == "tinyfish":
        valid = {
            "api_key_env": "KEY",
            "search_api_url": "https://s.test",
            "fetch_api_url": "https://f.test",
        }
    elif name == "brightdata":
        valid.update(search_zone="search", fetch_zone="fetch")
    members = [valid, {**valid, field: value}]
    data = {
        "providers": {
            name: {
                "instances": [
                    {
                        "endpoint": _FETCH[name],
                        "name": _FETCH[name],
                        "interface": "fetch",
                        "enabled": True,
                    }
                ],
                "credentials": members,
            }
        }
    }
    with pytest.raises(ConfigFailure) as error:
        resolve_with_postprocessor(
            data,
            {"KEY": "x"},
        )
    assert f"providers.{name}.credentials[1].{field}" in str(error.value)
    assert "private.invalid" not in str(error.value)


@pytest.mark.parametrize("name", ["jina", "zenrows", "decodo", "deepseek"])
@pytest.mark.parametrize(
    "fields",
    [{}, {"credentials": []}, {"credentials": {}}, {"credentials": "x"}, {"credentials": [False]}],
)
def test_web_credentials_must_be_a_nonempty_array_of_tables(
    name: str, fields: dict[str, object]
) -> None:
    config = {
        "providers": {
            name: {
                "instances": [
                    {
                        "endpoint": _FETCH[name],
                        "interface": "fetch",
                        "name": _FETCH[name],
                        "enabled": True,
                    }
                ],
                **fields,
            }
        }
    }
    with pytest.raises(ConfigFailure, match=rf"providers\.{name}\.credentials"):
        resolve_with_postprocessor(
            config,
            {},
        )


@pytest.mark.parametrize(
    ("name", "field"),
    [
        ("firecrawl", "search_limit"),
        ("parallel", "mode"),
        ("open_websearch", "engines"),
        ("tavily", "fetch_zone"),
        ("tinyfish", "api_url"),
        ("jina", "base_url"),
        ("jina", "use_proxy"),
        ("jina", "credentials"),
        ("jina", "arbitrary_option"),
        *(
            (name, field)
            for name in ("zenrows", "decodo", "deepseek")
            for field in ("search_api_url", "fetch_api_url", "arbitrary_option")
        ),
    ],
)
@pytest.mark.parametrize("enabled", [False, True])
def test_web_credentials_reject_unregistered_overrides(
    name: str, field: str, enabled: bool
) -> None:
    member: dict[str, object] = (
        {"search_api_url": "https://search.example", "fetch_api_url": "https://fetch.example"}
        if name == "tinyfish"
        else {"api_url": "https://provider.example"}
    )
    if name not in {"jina", "open_websearch"}:
        member["api_key_env"] = "KEY"
    config = {
        "providers": {
            name: {
                "instances": [
                    {
                        "endpoint": _FETCH[name],
                        "name": _FETCH[name],
                        "interface": "fetch",
                        "enabled": enabled,
                    }
                ],
                "credentials": [member],
            }
        }
    }
    registry = builtin_definitions()
    environment = {"KEY": "synthetic-key"}
    resolve_with_postprocessor(config, environment, catalog=registry)

    member[field] = "private.invalid"
    message = (
        f"{field} belongs in providers.{name}"
        if field in {"credentials", "use_proxy"}
        else "contains an unknown credential option"
    )
    with pytest.raises(ConfigFailure, match=message) as error:
        resolve_with_postprocessor(config, environment, catalog=registry)
    assert f"providers.{name}.credentials[0]" in str(error.value)
    assert "private.invalid" not in str(error.value)


@pytest.mark.parametrize("name", ["tinyfish", "apify"])
@pytest.mark.parametrize(
    ("search", "fetch"), [(True, True), (True, False), (False, True), (False, False)]
)
def test_dual_endpoint_credentials_keep_member_options(
    name: str, search: bool, fetch: bool
) -> None:
    table = {
        "instances": [
            {
                "name": _SEARCH[name],
                "endpoint": _SEARCH[name],
                "interface": "web",
                "enabled": search,
            },
            {
                "name": _FETCH[name],
                "endpoint": _FETCH[name],
                "interface": "fetch",
                "enabled": fetch,
            },
        ],
        "use_proxy": False,
        "credential_strategy": "fill_first",
        "credentials": [
            {
                "api_key_env": "FIRST",
                "search_api_url": "https://s1.example/search%20path/?q=query%20",
                "fetch_api_url": "http://f1.example/path%23tag/?q=%23topic",
                "max_concurrency": 3,
                "rate_limits": [{"requests": 4, "period_seconds": 60}],
                "min_interval_seconds": 0.25,
            },
            {
                "api_key_env": "SECOND",
                "search_api_url": "https://s2.example",
                "fetch_api_url": "https://f2.example",
            },
        ],
    }
    environment = {"FIRST": "one", "SECOND": "two"} if search or fetch else {}
    [provider, _] = resolve_with_postprocessor(
        {"providers": {name: table}},
        environment,
    ).providers
    assert [(i.interface, i.enabled) for i in provider.instances] == [
        ("web", search),
        ("fetch", fetch),
    ]
    assert provider.use_proxy is False and provider.credential_strategy == "fill_first"
    if not (search or fetch):
        assert provider.credentials == ()
        return
    first, second = provider.credentials
    assert dict(first.options) == {
        "search_api_url": "https://s1.example/search%20path/?q=query%20",
        "fetch_api_url": "http://f1.example/path%23tag/?q=%23topic",
    }
    assert dict(second.options) == {
        "search_api_url": "https://s2.example",
        "fetch_api_url": "https://f2.example",
    }
    assert first.api_key is not None and first.api_key.reveal() == environment["FIRST"]
    assert second.api_key is not None and second.api_key.reveal() == environment["SECOND"]
    assert first.max_concurrency == 3 and second.max_concurrency is None
    assert [(w.requests, w.period_seconds) for w in first.rate_policy.windows] == [(4, 60)]
    assert first.rate_policy.min_interval_seconds == 0.25
    assert second.rate_policy.windows == () and second.rate_policy.min_interval_seconds is None


@pytest.mark.parametrize("switch", ["web_search", "web_fetch"])
@pytest.mark.parametrize("field", ["search_api_url", "fetch_api_url"])
@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        9,
        "private.invalid",
        "ftp://private.invalid",
        "https:///private.invalid",
        "https://private.invalid:99999",
        pytest.param("https://member:fixture@private.invalid/", id="userinfo"),
        pytest.param("https://private.invalid/a\nb", id="embedded-newline"),
        pytest.param("https://☃.private.invalid/", id="invalid-idna"),
        pytest.param(" https://private.invalid/", id="leading-space"),
        pytest.param("https://private.invalid/path ", id="trailing-space"),
        pytest.param("https://private.invalid/path\n", id="trailing-newline"),
        pytest.param("https://private.invalid/path?q=ok#fixture", id="fragment"),
    ],
)
def test_apify_credential_endpoints(switch: str, field: str, value: object) -> None:
    valid = {
        "api_key_env": "KEY",
        "search_api_url": "https://s.example",
        "fetch_api_url": "https://f.example",
    }
    invalid: dict[str, object] = dict(valid)
    if value is None:
        del invalid[field]
    else:
        invalid[field] = value
    table = {
        "instances": [
            {
                "name": switch,
                "endpoint": switch,
                "interface": "web" if switch == "web_search" else "fetch",
                "enabled": True,
            }
        ],
        "credentials": [valid, invalid],
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {"providers": {"apify": table}},
            {"KEY": "fixture"},
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    message = str(caught.value)
    assert "providers.apify.credentials[1]" in message
    assert field in message
    assert "private.invalid" not in message
    assert "fixture" not in message


@pytest.mark.parametrize("key_env", [None, "", "MISSING", "EMPTY"])
def test_apify_requires_member_key(key_env: str | None) -> None:
    member = {"search_api_url": "https://s.example", "fetch_api_url": "https://f.example"}
    if key_env is not None:
        member["api_key_env"] = key_env
    table = {
        "instances": [
            {"name": "web_fetch", "interface": "fetch", "endpoint": "web_fetch", "enabled": True}
        ],
        "credentials": [member],
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {"providers": {"apify": table}},
            {"EMPTY": ""},
        )
    assert "providers.apify.credentials[0]" in str(caught.value)


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize(
    ("extra", "member", "reason"),
    [
        ({"actor": "unknown"}, {}, "contains an unknown config key"),
        ({}, {"actor": "unknown"}, "unknown credential option"),
        ({}, {"api_url": "invalid"}, "unknown credential option"),
        ({}, {"max_concurrency": 0}, "max_concurrency"),
        ({}, {"rate_limits": 0}, "rate_limits"),
        ({}, {"min_interval_seconds": 0}, "min_interval_seconds"),
    ],
)
def test_apify_rejects_unknown_options_and_invalid_limits(
    enabled: bool, extra: dict[str, object], member: dict[str, object], reason: str
) -> None:
    table = {
        "instances": [
            {"name": "web_search", "interface": "web", "endpoint": "web_search", "enabled": enabled}
        ],
        "credentials": [member],
        **extra,
    }
    with pytest.raises(ConfigFailure, match=reason):
        resolve_with_postprocessor(
            {"providers": {"apify": table}},
            {},
        )


def _factory(**_kwargs: object) -> Never:
    raise AssertionError("Configuration must not create an adapter")


def _catalog() -> dict[str, ProviderDefinition]:
    tavily = builtin_definitions()["tavily"]
    search = EndpointDefinition.single(
        "web", replace(tavily.endpoints["search"].bindings["web"], factory=_factory, policy=None)
    )
    fetch = EndpointDefinition.single(
        "fetch",
        replace(tavily.endpoints["extract"].bindings["fetch"], factory=_factory, policy=None),
    )
    return {
        "dual": ProviderDefinition(
            "dual",
            {"search": search, "fetch": fetch},
            allowed_config_keys=frozenset(
                {"api_url", "mode", "search_fetch_policy", "extract_fetch_policy"}
            ),
            required_config_keys=frozenset(),
        ),
        "search_only": ProviderDefinition(
            "search_only", {"search": search}, required_config_keys=frozenset()
        ),
        "disabled_custom": ProviderDefinition(
            "disabled_custom",
            {"search": search},
            allowed_config_keys=frozenset({"mode"}),
            required_config_keys=frozenset(),
        ),
    }


def _optional_catalog(*, required: bool = False) -> dict[str, ProviderDefinition]:
    return {
        "optional": replace(
            _catalog()["search_only"],
            name="optional",
            allowed_config_keys=frozenset(),
            authentication="required" if required else "optional",
        )
    }


def test_optional_web_provider_resolves_without_key() -> None:
    data = {
        "providers": {
            "optional": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credentials": [{}],
            }
        }
    }
    [provider, _] = resolve_with_postprocessor(data, {}, catalog=_optional_catalog()).providers
    assert provider.credentials[0].api_key_env is None
    assert provider.credentials[0].api_key is None


def test_optional_web_provider_resolves_explicit_key() -> None:
    env_name = "ENV_A"
    data = {
        "providers": {
            "optional": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credentials": [{"api_key_env": env_name}],
            }
        }
    }
    [provider, _] = resolve_with_postprocessor(
        data, {"ENV_A": "synthetic-value"}, catalog=_optional_catalog()
    ).providers
    assert provider.credentials[0].api_key_env == "ENV_A"
    assert isinstance(provider.credentials[0].api_key, SecretValue)
    assert provider.credentials[0].api_key.reveal() == "synthetic-value"
    assert "synthetic-value" not in repr(provider.credentials[0].api_key)


@pytest.mark.parametrize(
    ("env_name", "environ"),
    [("", {}), ("   ", {}), (17, {}), (None, {}), ("ENV_A", {}), ("ENV_A", {"ENV_A": ""})],
)
def test_optional_web_provider_rejects_invalid_explicit_key(
    env_name: object, environ: dict[str, str]
) -> None:
    data = {
        "providers": {
            "optional": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credentials": [{"api_key_env": env_name}],
            }
        }
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(data, environ, catalog=_optional_catalog())
    assert caught.value.code is ErrorCode.CONFIG_ERROR


def test_required_key_takes_precedence_over_optional() -> None:
    data = {
        "providers": {
            "optional": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credentials": [{}],
            }
        }
    }
    with pytest.raises(ConfigFailure, match="requires api_key_env"):
        resolve_with_postprocessor(data, {}, catalog=_optional_catalog(required=True))


def test_resolve_native_web_or_fail_startup() -> None:
    data = {
        "providers": {
            "dual": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
                    {"name": "fetch", "interface": "fetch", "endpoint": "fetch", "enabled": True},
                ],
                "credentials": [
                    {
                        "api_key_env": "DUAL_KEY",
                        "max_concurrency": 5,
                        "api_url": "https://api.example.test",
                    }
                ],
                "mode": "fast",
                "search_fetch_policy": {"max_age_seconds": 3600},
                "extract_fetch_policy": {
                    "timeout_seconds": 30,
                    "disable_cache_fallback": True,
                },
            },
            "search_only": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": False}
                ],
                "credentials": [{"api_url": "https://disabled.example.test"}],
            },
        }
    }

    resolved = resolve_with_postprocessor(data, {"DUAL_KEY": "super-secret"}, catalog=_catalog())
    assert resolved.fetch_order == (InstanceKey("dual", "fetch"),)
    dual = resolved.providers[0]
    assert dual.name == "dual"
    assert any(i.interface == "web" and i.enabled for i in dual.instances) is True
    assert any(i.interface == "fetch" and i.enabled for i in dual.instances) is True
    assert dual.credentials[0].max_concurrency == 5
    assert dual.credentials[0].api_key_env == "DUAL_KEY"
    assert dual.credentials[0].api_key is not None
    assert dual.credentials[0].api_key.reveal() == "super-secret"
    assert "super-secret" not in repr(dual.credentials[0].api_key)
    assert dict(dual.credentials[0].options) == {
        "api_url": "https://api.example.test",
        "mode": "fast",
        "search_fetch_policy": {"max_age_seconds": 3600},
        "extract_fetch_policy": {
            "timeout_seconds": 30,
            "disable_cache_fallback": True,
        },
    }
    assert "web" not in dual.credentials[0].options
    assert "fetch" not in dual.credentials[0].options
    assert "api_key_env" not in dual.credentials[0].options
    assert "max_concurrency" not in dual.credentials[0].options

    disabled = resolved.providers[1]
    assert disabled.name == "search_only"
    assert any(i.interface == "web" and i.enabled for i in disabled.instances) is False
    assert disabled.credentials == ()


def test_jina_resolves_without_key() -> None:
    data = {
        "providers": {
            "jina": {
                "instances": [
                    {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True}
                ],
                "credentials": [{"max_concurrency": 5, "api_url": "https://reader.example.test"}],
            },
        }
    }

    resolved = resolve_with_postprocessor(data, {})

    [jina, _] = resolved.providers
    assert jina.name == "jina"
    assert any(i.interface == "web" and i.enabled for i in jina.instances) is False
    assert any(i.interface == "fetch" and i.enabled for i in jina.instances) is True
    assert jina.credentials[0].max_concurrency == 5
    assert jina.credentials[0].api_key_env is None
    assert jina.credentials[0].api_key is None
    assert dict(jina.credentials[0].options) == {"api_url": "https://reader.example.test"}


def test_jina_rejects_api_key_env() -> None:
    data = {
        "providers": {
            "jina": {
                "instances": [
                    {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True}
                ],
                "credentials": [
                    {"api_key_env": "TEST_ENV", "api_url": "https://reader.example.test"}
                ],
            }
        }
    }

    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(data, {})

    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "providers.jina.credentials[0].api_key_env is not supported" in str(caught.value)


@pytest.mark.parametrize(
    ("provider_name", "provider_data", "environment"),
    [
        (
            "missing",
            {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credentials": [{"api_key_env": "KEY"}],
            },
            {"KEY": "x"},
        ),
        (
            "search_only",
            {
                "instances": [
                    {"name": "search", "endpoint": "search", "interface": "fetch", "enabled": True}
                ],
                "credentials": [{"api_key_env": "KEY", "api_url": "https://x"}],
            },
            {"KEY": "x"},
        ),
        (
            "dual",
            {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credentials": [{"api_key_env": "MISSING"}],
            },
            {},
        ),
        (
            "dual",
            {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credentials": [{"api_key_env": "KEY", "max_concurrency": 0}],
            },
            {"KEY": "x"},
        ),
        (
            "dual",
            {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
                ],
                "credentials": [{"api_key_env": "KEY"}],
                "unknown": True,
            },
            {"KEY": "x"},
        ),
    ],
)
def test_resolve_native_web_rejects_invalid_enabled_provider(
    provider_name: str,
    provider_data: dict[str, object],
    environment: dict[str, str],
) -> None:
    data = {"providers": {provider_name: provider_data}}
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(data, environment, catalog=_catalog())
    assert caught.value.code is ErrorCode.CONFIG_ERROR


@pytest.mark.parametrize(
    "provider_name, endpoint",
    [
        ("yuanbao", "search_pro"),
        ("zhihu", "zhihu_search"),
        ("zhihu", "global_search"),
        ("baiduqianfan", "web_search"),
        ("baiduqianfan", "agentic_search"),
        ("langsearch", "web_search"),
    ],
)
@pytest.mark.parametrize(
    ("row", "provider_data", "environment", "error_match"),
    [
        ({"enabled": True}, {"credentials": [{}]}, {}, "requires api_key_env"),
        (
            {"enabled": True},
            {"credentials": [{"api_key_env": "SERVICE_KEY"}]},
            {},
            "environment variable SERVICE_KEY is required",
        ),
        (
            {"enabled": True},
            {"credentials": [{"api_key_env": "SERVICE_KEY"}]},
            {"SERVICE_KEY": ""},
            "environment variable SERVICE_KEY is required",
        ),
        (
            {"enabled": True, "interface": "fetch"},
            {"credentials": [{"api_key_env": "SERVICE_KEY"}]},
            {"SERVICE_KEY": "synthetic-service-value"},
            r"\[0\].interface must be one of web",
        ),
        (
            {"enabled": True},
            {
                "credentials": [{"api_key_env": "SERVICE_KEY", "rate_limits": 3}],
            },
            {"SERVICE_KEY": "synthetic-service-value"},
            "rate_limits must be an array of tables",
        ),
        (
            {"enabled": True},
            {
                "credentials": [{"api_key_env": "SERVICE_KEY"}],
                "unknown": True,
            },
            {"SERVICE_KEY": "synthetic-service-value"},
            "contains an unknown config key",
        ),
        (
            {"enabled": True},
            {
                "credentials": [{"api_key_env": "SERVICE_KEY", "unknown": True}],
            },
            {"SERVICE_KEY": "synthetic-service-value"},
            "unknown credential option",
        ),
        (
            {"enabled": True},
            {
                "credentials": [
                    {
                        "api_key_env": "SERVICE_KEY",
                        "rate_limits": [{"requests": 0, "period_seconds": 1}],
                    }
                ],
            },
            {"SERVICE_KEY": "synthetic-service-value"},
            r"rate_limits\[0\]\.requests",
        ),
        (
            {"enabled": False},
            {"unknown": True},
            {},
            "contains an unknown config key",
        ),
    ],
    ids=[
        "missing-env-name",
        "missing-env-value",
        "empty-env-value",
        "unsupported-fetch",
        "invalid-rate-limits",
        "unknown-option",
        "unknown-credential-option",
        "invalid-rate-window",
        "disabled-unknown-option",
    ],
)
def test_service_key_search_config_rejects_invalid_provider(
    provider_name: str,
    endpoint: str,
    row: dict[str, object],
    provider_data: dict[str, object],
    environment: dict[str, str],
    error_match: str,
) -> None:
    provider_data = {
        "instances": [{"name": endpoint, "interface": "web", "endpoint": endpoint, **row}],
        **provider_data,
    }
    if provider_name == "langsearch":
        members = provider_data.get("credentials", [])
        assert isinstance(members, list)
        provider_data = {
            **provider_data,
            "credentials": [{**member, "api_url": "https://service.test"} for member in members],
        }
    with pytest.raises(ConfigFailure, match=error_match) as caught:
        resolve_with_postprocessor(
            {"providers": {provider_name: provider_data}},
            environment,
        )

    assert caught.value.code is ErrorCode.CONFIG_ERROR


@pytest.mark.parametrize("provider_name", ["yuanbao", "zhihu", "baiduqianfan", "langsearch"])
@pytest.mark.parametrize("api_url", [None, "https://service.example.test/gateway"])
def test_service_key_search_config_preserves_only_explicit_options(
    provider_name: str,
    api_url: str | None,
) -> None:
    provider_data: dict[str, object] = {
        "instances": [
            {
                "endpoint": _SEARCH[provider_name],
                "interface": "web",
                "name": _SEARCH[provider_name],
                "enabled": True,
            }
        ],
    }
    if provider_name == "langsearch" and api_url is None:
        provider_data["credentials"] = [{"api_key_env": "SERVICE_KEY"}]
        with pytest.raises(ConfigFailure, match="api_url"):
            resolve_with_postprocessor(
                {"providers": {provider_name: provider_data}}, {"SERVICE_KEY": "fixture"}
            )
        return
    options = {} if api_url is None else {"api_url": api_url}
    provider_data["credentials"] = [{"api_key_env": "SERVICE_KEY", **options}]

    resolved = resolve_with_postprocessor(
        {"providers": {provider_name: provider_data}},
        {"SERVICE_KEY": "synthetic-service-value"},
    )

    [provider, _] = resolved.providers
    assert provider.name == provider_name
    assert any(i.interface == "web" and i.enabled for i in provider.instances) is True
    assert any(i.interface == "fetch" and i.enabled for i in provider.instances) is False
    assert provider.credentials[0].api_key_env == "SERVICE_KEY"
    assert provider.credentials[0].api_key is not None
    assert provider.credentials[0].api_key.reveal() == "synthetic-service-value"
    assert dict(provider.credentials[0].options) == options


@pytest.mark.parametrize("provider_name", ["yuanbao", "zhihu", "baiduqianfan", "langsearch"])
@pytest.mark.parametrize("api_key_env", [None, "UNAVAILABLE_SERVICE_KEY"])
def test_disabled_service_key_search_provider_skips_credentials(
    provider_name: str,
    api_key_env: str | None,
) -> None:
    class UnreadableEnvironment(UserDict[str, str]):
        def __getitem__(self, key: str) -> str:
            raise AssertionError(f"Disabled provider read environment variable {key}")

    provider_data: dict[str, object] = {
        "instances": [
            {
                "endpoint": _SEARCH[provider_name],
                "interface": "web",
                "name": _SEARCH[provider_name],
                "enabled": False,
            }
        ],
    }
    credential = {"api_url": "https://disabled.example.test"}
    if api_key_env is not None:
        credential["api_key_env"] = api_key_env
    provider_data["credentials"] = [credential]

    resolved = resolve_with_postprocessor(
        {"providers": {provider_name: provider_data}},
        UnreadableEnvironment(),
    )

    [provider, _] = resolved.providers
    assert provider.name == provider_name
    assert any(i.interface == "web" and i.enabled for i in provider.instances) is False
    assert any(i.interface == "fetch" and i.enabled for i in provider.instances) is False
    assert provider.credentials == ()
    assert not any(i.enabled for i in provider.instances) and not provider.active


@pytest.mark.parametrize("enabled", [True, False])
def test_baiduqianfan_example_key_is_required_only_for_enabled_search(enabled: bool) -> None:
    key_env = "BAIDUQIANFAN_API_KEY"
    config = {
        "providers": {
            "baiduqianfan": {
                "instances": [
                    {
                        "name": "web_search",
                        "interface": "web",
                        "endpoint": "web_search",
                        "enabled": enabled,
                    }
                ],
                "credentials": [{"api_key_env": key_env}],
            }
        }
    }
    environment = {key_env: "example-service-key"} if enabled else {}
    [provider, _] = resolve_with_postprocessor(
        config,
        environment,
    ).providers

    assert any(i.interface == "web" and i.enabled for i in provider.instances) is enabled
    assert any(i.interface == "fetch" and i.enabled for i in provider.instances) is False
    if enabled:
        assert provider.credentials[0].api_key_env == key_env
        assert (
            provider.credentials[0].api_key is not None
            and provider.credentials[0].api_key.reveal() == environment[key_env]
        )
    else:
        assert provider.credentials == ()


def test_disabled_parallel_requires_no_credential_and_preserves_allowed_options() -> None:
    web: dict[str, object] = {
        "name": "search",
        "endpoint": "search",
        "interface": "web",
        "enabled": False,
        "extra_body": {"mode": "fast"},
    }
    member = {"api_url": "https://parallel.example.test"}
    fetch: dict[str, object] = {
        "name": "extract",
        "endpoint": "extract",
        "interface": "fetch",
        "enabled": False,
        "extra_body": {"advanced_settings": {"fetch_policy": {"max_age_seconds": 600}}},
    }
    data = {
        "providers": {
            "parallel": {
                "instances": [web, fetch],
                "credentials": [member],
            }
        }
    }

    resolved = resolve_with_postprocessor(data, {})

    [parallel, _] = resolved.providers
    assert parallel.name == "parallel"
    assert parallel.credentials == ()
    assert not any(i.enabled for i in parallel.instances) and not parallel.active
    web["enabled"] = fetch["enabled"] = True
    member["api_key_env"] = "KEY"
    active, _ = resolve_with_postprocessor(data, {"KEY": "fixture"}).providers
    assert active.instances[0].defaults == {"mode": "fast"}
    assert active.instances[1].defaults == {
        "advanced_settings": {"fetch_policy": {"max_age_seconds": 600}}
    }


def test_disabled_parallel_still_rejects_unknown_top_level_option() -> None:
    data = {
        "providers": {
            "parallel": {
                "instances": [
                    {"name": "search", "interface": "web", "endpoint": "search", "enabled": False},
                    {
                        "name": "extract",
                        "interface": "fetch",
                        "endpoint": "extract",
                        "enabled": False,
                    },
                ],
                "unknown": True,
            }
        }
    }

    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(data, {})

    assert caught.value.code is ErrorCode.CONFIG_ERROR


@pytest.mark.parametrize(
    ("provider_name", "unsupported_flag"),
    [
        ("scrapingant", "web"),
        ("serpapi", "fetch"),
        ("jina", "web"),
    ],
)
def test_new_provider_capabilities_are_enforced_by_generic_config_resolution(
    provider_name: str,
    unsupported_flag: str,
) -> None:
    endpoint = {"jina": "reader", "serpapi": "search", "scrapingant": "markdown"}[provider_name]
    data = {
        "providers": {
            provider_name: {
                "instances": [
                    {
                        "name": endpoint,
                        "endpoint": endpoint,
                        "interface": unsupported_flag,
                        "enabled": True,
                    }
                ],
                "credentials": [{"api_key_env": "KEY", "api_url": "https://provider.example.test"}],
            }
        }
    }

    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            data,
            {"KEY": "secret"},
        )

    assert caught.value.code is ErrorCode.CONFIG_ERROR
    allowed = "web" if unsupported_flag == "fetch" else "fetch"
    assert (
        caught.value.message
        == f"providers.{provider_name}.instances[0].interface must be one of {allowed}"
    )


def test_new_provider_allowed_options_flow_through_generic_resolution() -> None:
    data = {
        "providers": {
            "brightdata": {
                "instances": [
                    {"endpoint": "request", "interface": "web", "name": "search", "enabled": True},
                    {"endpoint": "request", "interface": "fetch", "name": "fetch", "enabled": True},
                ],
                "credentials": [
                    {
                        "api_key_env": "BRIGHT_KEY",
                        "api_url": "https://bright.example.test",
                        "max_concurrency": 7,
                    }
                ],
                "search_zone": "search-zone",
                "fetch_zone": "fetch-zone",
            },
            "scrape_do": {
                "instances": [
                    {
                        "name": "google_search",
                        "interface": "web",
                        "endpoint": "google_search",
                        "enabled": True,
                    },
                    {"name": "scrape", "interface": "fetch", "endpoint": "scrape", "enabled": True},
                ],
                "credentials": [
                    {"api_key_env": "SCRAPE_KEY", "api_url": "https://scrape.example.test"}
                ],
            },
        }
    }

    resolved = resolve_with_postprocessor(
        data,
        {"BRIGHT_KEY": "bright-secret", "SCRAPE_KEY": "scrape-secret"},
    )
    brightdata, scrape_do, _ = resolved.providers

    assert dict(brightdata.credentials[0].options) == {
        "api_url": "https://bright.example.test",
        "search_zone": "search-zone",
        "fetch_zone": "fetch-zone",
    }
    assert brightdata.credentials[0].max_concurrency == 7
    assert brightdata.credentials[0].api_key is not None
    assert brightdata.credentials[0].api_key.reveal() == "bright-secret"
    assert "bright-secret" not in repr(brightdata.credentials[0].api_key)
    for shared_key in ("web", "fetch", "api_key_env", "max_concurrency"):
        assert shared_key not in brightdata.credentials[0].options

    assert dict(scrape_do.credentials[0].options) == {"api_url": "https://scrape.example.test"}
    assert scrape_do.credentials[0].api_key is not None
    assert scrape_do.credentials[0].api_key.reveal() == "scrape-secret"


def test_new_provider_unknown_option_is_rejected_generically() -> None:
    data = {
        "providers": {
            "scraperapi": {
                "instances": [
                    {
                        "name": "google_search",
                        "interface": "web",
                        "endpoint": "google_search",
                        "enabled": True,
                    }
                ],
                "credentials": [
                    {"api_key_env": "KEY", "api_url": "https://scraperapi.example.test"}
                ],
                "country": "us",
            }
        }
    }

    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            data,
            {"KEY": "secret"},
        )

    assert caught.value.code is ErrorCode.CONFIG_ERROR


@pytest.mark.parametrize("field", ["api_url", "search_zone", "fetch_zone"])
def test_disabled_new_provider_validates_explicit_options(field: str) -> None:
    table: dict[str, object] = {
        "instances": [
            {"endpoint": "request", "interface": "web", "name": "search", "enabled": False},
            {"endpoint": "request", "interface": "fetch", "name": "fetch", "enabled": False},
        ]
    }
    if field == "api_url":
        table["credentials"] = [{"api_url": " "}]
    else:
        table[field] = " "
    with pytest.raises(ConfigFailure, match=field):
        resolve_with_postprocessor({"providers": {"brightdata": table}}, {})


_NEW_KEYED_PROVIDERS = (
    "doubao",
    "youcom",
    "keenable",
    "nimble",
    "context_dev",
    "valyu",
    "zenrows",
    "decodo",
    "deepseek",
)
_NEW_PROVIDERS = (*_NEW_KEYED_PROVIDERS, "open_websearch")


@pytest.mark.parametrize("provider_name", _NEW_PROVIDERS)
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "7"])
def test_new_provider_rejects_invalid_concurrency_override(
    provider_name: str,
    value: object,
) -> None:
    with pytest.raises(ConfigFailure, match="positive integer"):
        resolve_with_postprocessor(
            {"providers": {provider_name: {"credentials": [{"max_concurrency": value}]}}},
            {},
        )


@pytest.mark.parametrize("provider_name", _NEW_PROVIDERS)
def test_new_provider_has_no_default_concurrency(provider_name: str) -> None:
    member = (
        {}
        if provider_name == "open_websearch"
        else {"api_key_env": "KEY", "api_url": "https://example.test"}
    )
    [provider, _] = resolve_with_postprocessor(
        {
            "providers": {
                provider_name: {
                    "instances": [
                        {
                            "endpoint": _SEARCH[provider_name],
                            "name": _SEARCH[provider_name],
                            "enabled": True,
                            "interface": "web",
                        }
                    ],
                    "credentials": [member],
                }
            }
        },
        {"KEY": "x"},
    ).providers
    assert provider.credentials[0].max_concurrency is None


@pytest.mark.parametrize("provider_name", _NEW_PROVIDERS)
@pytest.mark.parametrize("option", ["live", "count", "limit", "searchMode"])
@pytest.mark.parametrize("enabled", [False, True])
def test_new_provider_rejects_unknown_vendor_options_even_when_disabled(
    provider_name: str,
    option: str,
    enabled: bool,
) -> None:
    rows: dict[str, list[dict[str, object]]] = {
        "instances": [
            {
                "endpoint": _SEARCH[provider_name],
                "name": "web",
                "enabled": enabled,
                "interface": "web",
            }
        ],
    }
    rows["instances"].append(
        {
            "endpoint": _FETCH[provider_name],
            "name": "fetch",
            "enabled": enabled,
            "interface": "fetch",
        }
    )
    table: dict[str, object] = {
        **rows,
        option: True,
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {"providers": {provider_name: table}},
            {},
        )
    assert caught.value.message == _unsupported_field(provider_name)


@pytest.mark.parametrize(
    "provider_name",
    [name for name in _WEB_PROVIDERS if name != "open_websearch"],
)
def test_engines_are_not_a_shared_option(provider_name: str) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {"providers": {provider_name: {"engines": ["google"]}}},
            {},
        )
    assert caught.value.message == _unsupported_field(provider_name)


def test_disabled_open_websearch_validates_engines_without_resolving_credentials() -> None:
    engines = ["bing", "duckduckgo"]
    web: dict[str, object] = {
        "name": "search",
        "endpoint": "search",
        "interface": "web",
        "enabled": False,
        "extra_body": {"engines": engines},
    }
    table = {
        "instances": [web],
        "credentials": [{"api_url": "https://local.test"}],
    }
    data = {"providers": {"open_websearch": table}}
    provider, _ = resolve_with_postprocessor(data, {}).providers
    assert not provider.active and provider.credentials == ()
    web["enabled"] = True
    active, _ = resolve_with_postprocessor(data, {}).providers
    defaults = active.instances[0].defaults
    assert defaults == {"engines": engines}
    assert defaults["engines"] is not engines


@pytest.mark.parametrize("provider_name", _NEW_PROVIDERS)
@pytest.mark.parametrize("use_proxy", [False, True])
def test_new_provider_options_preserve_shared_fields(provider_name: str, use_proxy: bool) -> None:
    engines = ["google", "bing", "google"]
    rows: dict[str, list[dict[str, object]]] = {
        "instances": [
            {"endpoint": _SEARCH[provider_name], "name": "web", "enabled": True, "interface": "web"}
        ],
    }
    rows["instances"].append(
        {"endpoint": _FETCH[provider_name], "name": "fetch", "enabled": True, "interface": "fetch"}
    )
    member: dict[str, object] = {
        "api_url": "https://provider.example.test/",
        "max_concurrency": 7,
        "rate_limits": [{"requests": 10, "period_seconds": 2}],
        "min_interval_seconds": 0.25,
    }
    expected: dict[str, object] = {"api_url": "https://provider.example.test/"}
    if provider_name in _NEW_KEYED_PROVIDERS:
        member["api_key_env"] = "KEY"
    else:
        rows["instances"][0]["extra_body"] = {"engines": engines}
    table: dict[str, object] = {
        **rows,
        "credentials": [member],
        "use_proxy": use_proxy,
        "credential_strategy": "fill_first",
    }
    [provider, _] = resolve_with_postprocessor(
        {"providers": {provider_name: table}},
        {"KEY": "fixture-value"},
    ).providers
    assert provider.use_proxy is use_proxy
    assert provider.credential_strategy == "fill_first"
    assert dict(provider.credentials[0].options) == expected
    assert provider.credentials[0].max_concurrency == 7
    assert [
        (window.requests, window.period_seconds)
        for window in provider.credentials[0].rate_policy.windows
    ] == [(10, 2)]
    assert provider.credentials[0].rate_policy.min_interval_seconds == 0.25
    if provider_name == "open_websearch":
        assert "engines" not in provider.credentials[0].options
        assert provider.instances[0].defaults == {"engines": engines}


@pytest.mark.parametrize("provider_name", _NEW_PROVIDERS)
@pytest.mark.parametrize(
    ("search", "fetch"), [(False, False), (True, False), (False, True), (True, True)]
)
def test_new_provider_independent_capability_switches(
    provider_name: str,
    search: bool,
    fetch: bool,
) -> None:
    member: dict[str, object] = {"api_url": "https://example.test"}
    rows: dict[str, list[dict[str, object]]] = {
        "instances": [
            {
                "endpoint": _SEARCH[provider_name],
                "name": "web",
                "enabled": search,
                "interface": "web",
            }
        ],
    }
    rows["instances"].append(
        {"endpoint": _FETCH[provider_name], "name": "fetch", "enabled": fetch, "interface": "fetch"}
    )
    table: dict[str, object] = {
        **rows,
        "credentials": [member],
    }
    environment = {}
    if provider_name in _NEW_KEYED_PROVIDERS:
        member["api_key_env"] = "KEY"
        if search or fetch:
            environment["KEY"] = "fixture-value"
    [provider, _] = resolve_with_postprocessor(
        {"providers": {provider_name: table}},
        environment,
    ).providers
    assert [(i.key.instance, i.interface, i.enabled) for i in provider.instances] == [
        ("web", "web", search),
        ("fetch", "fetch", fetch),
    ]
    assert provider.use_proxy is True
    assert provider.credential_strategy == "round_robin"
    if not search and not fetch:
        assert provider.credentials == ()
    elif provider_name in _NEW_KEYED_PROVIDERS:
        assert provider.credentials[0].api_key is not None
    else:
        assert provider.credentials[0].api_key is None


@pytest.mark.parametrize("include_key", [False, True])
def test_open_websearch_credential_policy(include_key: bool) -> None:
    member: dict[str, object] = {}
    table: dict[str, object] = {
        "instances": [
            {"name": "search", "interface": "web", "endpoint": "search", "enabled": True},
            {"name": "fetch_web", "interface": "fetch", "endpoint": "fetch_web", "enabled": True},
        ],
        "credentials": [member],
    }
    if include_key:
        member["api_key_env"] = "KEY"
        with pytest.raises(ConfigFailure, match="api_key_env is not supported"):
            resolve_with_postprocessor(
                {"providers": {"open_websearch": table}},
                {"KEY": "fixture-value"},
            )
    else:
        [provider, _] = resolve_with_postprocessor(
            {"providers": {"open_websearch": table}},
            {},
        ).providers
        assert provider.credentials[0].api_key is None
        assert provider.credentials[0].api_key_env is None


@pytest.mark.parametrize("provider_name", _NEW_KEYED_PROVIDERS)
def test_new_keyed_provider_resolves_only_explicit_secret(provider_name: str) -> None:
    data = {
        "providers": {
            provider_name: {
                "instances": [
                    {
                        "endpoint": _SEARCH[provider_name],
                        "name": _SEARCH[provider_name],
                        "enabled": True,
                        "interface": "web",
                    }
                ],
                "credentials": [{"api_key_env": "KEY", "api_url": "https://example.test"}],
            }
        }
    }
    [provider, _] = resolve_with_postprocessor(
        data,
        {"KEY": "fixture-value", "OTHER": "unused"},
    ).providers

    assert isinstance(provider.credentials[0].api_key, SecretValue)
    assert provider.credentials[0].api_key.reveal() == "fixture-value"
    assert provider.credentials[0].api_key_env == "KEY"
    assert "fixture-value" not in repr(provider.credentials[0].api_key)
    assert "fixture-value" not in repr(provider)


@pytest.mark.parametrize("provider_name", _NEW_KEYED_PROVIDERS)
@pytest.mark.parametrize("credential", [None, "", "   ", "MISSING", "EMPTY"])
def test_new_keyed_provider_requires_named_environment_value(
    provider_name: str,
    credential: str | None,
) -> None:
    member = {"api_url": "https://example.test"}
    if credential is not None:
        member["api_key_env"] = credential
    table: dict[str, object] = {
        "instances": [
            {
                "endpoint": _FETCH[provider_name],
                "interface": "fetch",
                "name": _FETCH[provider_name],
                "enabled": True,
            }
        ],
        "credentials": [member],
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {"providers": {provider_name: table}},
            {"OTHER": "unused", "EMPTY": ""},
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.{provider_name}.credentials[0]" in str(caught.value)


@pytest.mark.parametrize(
    "name", ["nimble", "context_dev", "valyu", "zenrows", "decodo", "deepseek"]
)
@pytest.mark.parametrize(
    ("option", "field"),
    [
        ({"api_url": "  "}, "api_url"),
        ({"api_url": 9}, "api_url"),
        ({"max_concurrency": 0}, "max_concurrency"),
        ({"min_interval_seconds": -1}, "min_interval_seconds"),
        ({"rate_limits": {}}, "rate_limits"),
        ({"rate_limits": [{"requests": 0, "period_seconds": 1}]}, "rate_limits[0].requests"),
    ],
)
def test_rest_web_rejects_invalid_member_endpoint_or_interval(
    name: str, option: dict[str, object], field: str
) -> None:
    table = {
        "instances": [
            {"endpoint": _SEARCH[name], "name": _SEARCH[name], "enabled": True, "interface": "web"}
        ],
        "credentials": [{"api_key_env": "KEY", **option}],
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {"providers": {name: table}},
            {"KEY": "fixture"},
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.{name}.credentials[0].{field}" in str(caught.value)


def test_web_provider_resolves_multiple_rate_windows_without_adapter_options() -> None:
    from dataclasses import FrozenInstanceError

    [provider, _] = resolve_with_postprocessor(
        {
            "providers": {
                "dual": {
                    "instances": [
                        {
                            "name": "search",
                            "interface": "web",
                            "endpoint": "search",
                            "enabled": True,
                        }
                    ],
                    "mode": "fast",
                    "credentials": [
                        {
                            "api_key_env": "TEST_RATE",
                            "rate_limits": [
                                {"requests": 2, "period_seconds": 1},
                                {"requests": 30, "period_seconds": 60.5},
                            ],
                            "min_interval_seconds": 0.25,
                        }
                    ],
                }
            }
        },
        {"TEST_RATE": "x"},
        catalog=_catalog(),
    ).providers

    policy = provider.credentials[0].rate_policy
    assert isinstance(policy.windows, tuple)
    assert [(window.requests, window.period_seconds) for window in policy.windows] == [
        (2, 1.0),
        (30, 60.5),
    ]
    assert policy.min_interval_seconds == 0.25
    assert dict(provider.credentials[0].options) == {"mode": "fast"}
    with pytest.raises(FrozenInstanceError):
        policy.min_interval_seconds = 1.0  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        policy.windows[0].requests = 1  # type: ignore[misc]


@pytest.mark.parametrize(
    ("rate_fields", "expected_windows", "expected_interval"),
    [
        ({}, [], None),
        ({"rate_limits": []}, [], None),
        ({"rate_limits": [{"requests": 3, "period_seconds": 2}]}, [(3, 2.0)], None),
        (
            {
                "rate_limits": [
                    {"requests": 3, "period_seconds": 2},
                    {"requests": 10, "period_seconds": 60.5},
                ]
            },
            [(3, 2.0), (10, 60.5)],
            None,
        ),
        ({"min_interval_seconds": 0.125}, [], 0.125),
    ],
    ids=["default", "empty", "single", "multiple", "interval-only"],
)
def test_web_rate_policy_values(
    rate_fields: dict[str, object],
    expected_windows: list[tuple[int, float]],
    expected_interval: float | None,
) -> None:
    [provider, _] = resolve_with_postprocessor(
        {
            "providers": {
                "dual": {
                    "instances": [
                        {
                            "name": "search",
                            "interface": "web",
                            "endpoint": "search",
                            "enabled": True,
                        }
                    ],
                    "credentials": [{"api_key_env": "TEST_RATE", **rate_fields}],
                }
            }
        },
        {"TEST_RATE": "x"},
        catalog=_catalog(),
    ).providers
    windows = [(w.requests, w.period_seconds) for w in provider.credentials[0].rate_policy.windows]
    assert windows == expected_windows
    assert provider.credentials[0].rate_policy.min_interval_seconds == expected_interval
    assert dict(provider.credentials[0].options) == {}


@pytest.mark.parametrize(
    ("rate_limits", "field"),
    [
        (None, "rate_limits"),
        ({}, "rate_limits"),
        ((), "rate_limits"),
        ("do-not-echo-rate-value", "rate_limits"),
        ([None], "rate_limits[0]"),
        ([True], "rate_limits[0]"),
        ([[]], "rate_limits[0]"),
        ([{}], "rate_limits[0].requests"),
        ([{"requests": 2}], "rate_limits[0].period_seconds"),
        ([{"period_seconds": 1}], "rate_limits[0].requests"),
        (
            [{"requests": 2, "period_seconds": 1, "do-not-echo-key": "do-not-echo-value"}],
            "rate_limits[0]",
        ),
    ],
)
@pytest.mark.parametrize("enabled", [False, True])
def test_web_rate_policy_rejects_invalid_window_structure(
    rate_limits: object,
    field: str,
    enabled: bool,
) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {
                "providers": {
                    "dual": {
                        "instances": [
                            {
                                "name": "search",
                                "interface": "web",
                                "endpoint": "search",
                                "enabled": enabled,
                            }
                        ],
                        "credentials": [{"api_key_env": "TEST_RATE", "rate_limits": rate_limits}],
                    }
                }
            },
            {"TEST_RATE": "x"},
            catalog=_catalog(),
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.dual.credentials[0].{field}" in str(caught.value)
    assert "do-not-echo" not in str(caught.value)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "value",
    [0, -1, 1.0, 1.5, True, False, "3", {"do-not-echo": 1}, [1], None],
    ids=[
        "zero",
        "negative",
        "float",
        "fraction",
        "true",
        "false",
        "string",
        "nested",
        "array",
        "null",
    ],
)
def test_web_rate_policy_rejects_invalid_requests(value: object, enabled: bool) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {
                "providers": {
                    "dual": {
                        "instances": [
                            {
                                "name": "search",
                                "interface": "web",
                                "endpoint": "search",
                                "enabled": enabled,
                            }
                        ],
                        "credentials": [
                            {
                                "api_key_env": "TEST_RATE",
                                "rate_limits": [{"requests": value, "period_seconds": 1}],
                            }
                        ],
                    }
                }
            },
            {"TEST_RATE": "x"},
            catalog=_catalog(),
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "providers.dual.credentials[0].rate_limits[0].requests" in str(caught.value)
    assert "positive integer" in str(caught.value)
    assert "do-not-echo" not in str(caught.value)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("field", ["period_seconds", "min_interval_seconds"])
@pytest.mark.parametrize(
    "value",
    [
        0,
        -1,
        True,
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        10**1000,
        "3",
        {"do-not-echo": 1},
        [1],
        None,
    ],
    ids=[
        "zero",
        "negative",
        "true",
        "false",
        "nan",
        "inf",
        "negative-inf",
        "overflow",
        "string",
        "nested",
        "array",
        "null",
    ],
)
def test_web_rate_policy_rejects_invalid_seconds(
    value: object,
    field: str,
    enabled: bool,
) -> None:
    rate_fields = (
        {"rate_limits": [{"requests": 2, "period_seconds": value}]}
        if field == "period_seconds"
        else {"min_interval_seconds": value}
    )
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {
                "providers": {
                    "dual": {
                        "instances": [
                            {
                                "name": "search",
                                "interface": "web",
                                "endpoint": "search",
                                "enabled": enabled,
                            }
                        ],
                        "credentials": [{"api_key_env": "TEST_RATE", **rate_fields}],
                    }
                }
            },
            {"TEST_RATE": "x"},
            catalog=_catalog(),
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    path = f"rate_limits[0].{field}" if field == "period_seconds" else field
    assert f"providers.dual.credentials[0].{path}" in str(caught.value)
    assert "positive number" in str(caught.value)
    assert "do-not-echo" not in str(caught.value)


@pytest.mark.parametrize("name", ["dual", "disabled_custom"])
def test_disabled_web_rate_policy_needs_no_credentials(name: str) -> None:
    [provider, _] = resolve_with_postprocessor(
        {
            "providers": {
                name: {
                    "credentials": [
                        {
                            "rate_limits": [{"requests": 2, "period_seconds": 1}],
                            "min_interval_seconds": 0.5,
                        }
                    ],
                    "mode": "fast",
                }
            }
        },
        {},
        catalog=_catalog(),
    ).providers
    assert provider.credentials == ()
    assert not any(i.enabled for i in provider.instances) and not provider.active


def test_disabled_custom_web_rate_policy_is_still_validated() -> None:
    with pytest.raises(
        ConfigFailure, match=r"providers\.disabled_custom\.credentials\[0\]\.rate_limits"
    ):
        resolve_with_postprocessor(
            {"providers": {"disabled_custom": {"credentials": [{"rate_limits": "unused"}]}}},
            {},
            catalog=_catalog(),
        )


def test_web_rate_policy_preserves_enabled_provider_and_credential_checks() -> None:
    with pytest.raises(
        ConfigFailure, match=r'^providers\[0\] must be a known provider or type "llm"$'
    ):
        resolve_with_postprocessor(
            {
                "providers": {
                    "unknown": {
                        "instances": [
                            {
                                "name": "search",
                                "interface": "web",
                                "endpoint": "search",
                                "enabled": True,
                            }
                        ],
                        "credentials": [{"rate_limits": []}],
                    }
                }
            },
            {},
            catalog=_catalog(),
        )
    with pytest.raises(ConfigFailure, match="requires api_key_env"):
        resolve_with_postprocessor(
            {
                "providers": {
                    "dual": {
                        "instances": [
                            {
                                "name": "search",
                                "interface": "web",
                                "endpoint": "search",
                                "enabled": True,
                            }
                        ],
                        "credentials": [{"rate_limits": []}],
                    }
                }
            },
            {},
            catalog=_catalog(),
        )


def test_web_provider_is_frozen_and_defaults_to_proxy() -> None:
    from dataclasses import FrozenInstanceError

    [provider, _] = resolve_with_postprocessor(
        {
            "providers": {
                "jina": {
                    "instances": [
                        {
                            "name": "reader",
                            "interface": "fetch",
                            "endpoint": "reader",
                            "enabled": True,
                        }
                    ],
                    "credentials": [{"api_url": "https://jina.test"}],
                }
            }
        },
        {},
    ).providers
    assert provider.use_proxy is True
    assert provider.credentials[0].rate_policy.windows == ()
    assert provider.credentials[0].rate_policy.min_interval_seconds is None
    with pytest.raises(FrozenInstanceError):
        provider.use_proxy = False  # type: ignore[misc]


def test_no_auth_web_provider_resolves_rate_policy() -> None:
    [provider, _] = resolve_with_postprocessor(
        {
            "providers": {
                "jina": {
                    "instances": [
                        {
                            "name": "reader",
                            "interface": "fetch",
                            "endpoint": "reader",
                            "enabled": True,
                        }
                    ],
                    "credentials": [
                        {
                            "api_url": "https://jina.test",
                            "rate_limits": [{"requests": 2, "period_seconds": 1}],
                        }
                    ],
                }
            }
        },
        {},
    ).providers
    assert provider.credentials[0].api_key is None
    assert [
        (w.requests, w.period_seconds) for w in provider.credentials[0].rate_policy.windows
    ] == [(2, 1.0)]
    assert dict(provider.credentials[0].options) == {"api_url": "https://jina.test"}


@pytest.mark.parametrize("branch", ["disabled", "no_key", "with_key"])
@pytest.mark.parametrize(
    ("proxy_fields", "expected"),
    [({}, True), ({"use_proxy": True}, True), ({"use_proxy": False}, False)],
)
def test_web_provider_use_proxy_defaults_and_boolean_values(
    branch: str, proxy_fields: dict[str, object], expected: bool
) -> None:
    name = "jina" if branch == "no_key" else "firecrawl"
    member = {"api_url": "https://provider.example.test"}
    table: dict[str, object] = {"credentials": [member], **proxy_fields}
    environment = {}
    if branch == "no_key":
        table["instances"] = [
            {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": True}
        ]
    elif branch == "with_key":
        table["instances"] = [
            {"name": "search", "interface": "web", "endpoint": "search", "enabled": True}
        ]
        member["api_key_env"] = "TEST_KEY"
        environment["TEST_KEY"] = "fixture-value"
    [provider, _] = resolve_with_postprocessor(
        {"providers": {name: table}},
        environment,
    ).providers
    assert provider.use_proxy is expected
    if branch != "disabled":
        assert dict(provider.credentials[0].options) == {"api_url": "https://provider.example.test"}
    assert any(i.interface == "web" and i.enabled for i in provider.instances) is (
        branch == "with_key"
    )
    assert any(i.interface == "fetch" and i.enabled for i in provider.instances) is (
        branch == "no_key"
    )
    if branch == "disabled":
        assert provider.credentials == ()


@pytest.mark.parametrize(
    "name", ["firecrawl", "jina", "zenrows", "decodo", "deepseek", "disabled_custom"]
)
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("value", ["false", "do-not-echo-proxy", 0, 1, None, [], {}, ()])
def test_web_provider_use_proxy_is_strict_boolean(name: str, enabled: bool, value: object) -> None:
    table: dict[str, object] = {"use_proxy": value}
    if name == "jina":
        table["instances"] = [
            {"name": "reader", "interface": "fetch", "endpoint": "reader", "enabled": enabled}
        ]
    elif name != "disabled_custom":
        table["instances"] = [
            {
                "name": _SEARCH[name],
                "endpoint": _SEARCH[name],
                "enabled": enabled,
                "interface": "web",
            }
        ]
        table["credentials"] = [{"api_key_env": "TEST_KEY"}]
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {"providers": {name: table}},
            {"TEST_KEY": "fixture-value"} if enabled else {},
            catalog=_catalog() if name == "disabled_custom" else builtin_definitions(),
        )
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.{name}.use_proxy" in str(caught.value)
    assert "do-not-echo-proxy" not in str(caught.value)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "options",
    [
        {},
        {"search": {"limit": 1}},
        {"search": {"limit": 10}},
        {"search": {"limit": 100}},
        {"search": {"highlights": True}},
        {"search": {"highlights": False}},
        {"fetch": {"formats": ["markdown"]}},
        {"fetch": {"formats": ["rawHtml"]}},
        {"fetch": {"formats": ["rawHtml", "markdown"]}},
        {"fetch": {"parsers": []}},
        {"fetch": {"parsers": ["pdf"]}},
        {"fetch": {"parsers": ["image"]}},
        {"fetch": {"parsers": ["image", "pdf"]}},
        {
            "search": {"limit": 12, "highlights": False},
            "fetch": {"formats": ["markdown", "rawHtml"], "parsers": ["pdf", "image"]},
        },
    ],
)
def test_firecrawl_options_are_validated_before_runtime(
    options: dict[str, dict[str, object]], enabled: bool
) -> None:
    [provider, _] = resolve_with_postprocessor(
        {
            "providers": {
                "firecrawl": {
                    "instances": [
                        {
                            "name": "search",
                            "interface": "web",
                            "endpoint": "search",
                            "enabled": enabled,
                            "extra_body": options.get("search", {}),
                        },
                        {
                            "name": "scrape",
                            "interface": "fetch",
                            "endpoint": "scrape",
                            "enabled": enabled,
                            "extra_body": options.get("fetch", {}),
                        },
                    ],
                    "credentials": [{"api_url": "https://fire.test", "api_key_env": "TEST_KEY"}],
                    "use_proxy": False,
                }
            }
        },
        {"TEST_KEY": "x"} if enabled else {},
    ).providers
    assert all(
        member.options == {"api_url": "https://fire.test"} for member in provider.credentials
    )
    if enabled:
        assert provider.instances[0].defaults == options.get("search", {})
        assert provider.instances[1].defaults == options.get("fetch", {})
    else:
        assert not any(i.enabled for i in provider.instances)
    for operation, fields in options.items():
        policy = provider.instances[0 if operation == "search" else 1].policy
        assert policy is not None
        assert resolve_options(policy, {}, fields) == resolve_options(policy, fields, {})
    assert provider.use_proxy is False
    assert any(i.interface == "web" and i.enabled for i in provider.instances) is enabled
    assert any(i.interface == "fetch" and i.enabled for i in provider.instances) is enabled
    assert bool(provider.credentials and provider.credentials[0].api_key) is enabled


_INVALID_FIRECRAWL_LIMITS: list[object] = [0, -1, 101, True, False, 1.0, "10", None, [], {}]
_INVALID_FIRECRAWL_HIGHLIGHTS: list[object] = [0, 1, "false", None, [], {}, ()]
_INVALID_FIRECRAWL_CHOICES: list[object] = [
    "do-not-echo",
    None,
    1,
    True,
    {},
    (),
    ["do-not-echo"],
    [1],
    [None],
    [["do-not-echo"]],
    [{"do-not-echo": "value"}],
]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    ("operation", "field", "value"),
    [
        *[("search", "limit", value) for value in _INVALID_FIRECRAWL_LIMITS],
        *[("search", "highlights", value) for value in _INVALID_FIRECRAWL_HIGHLIGHTS],
        *[
            ("fetch", field, value)
            for field in ("formats", "parsers")
            for value in _INVALID_FIRECRAWL_CHOICES
        ],
        ("fetch", "formats", []),
        ("fetch", "formats", ["rawhtml"]),
        ("fetch", "formats", ["markdown", "markdown"]),
        ("fetch", "formats", ["markdown", {"do-not-echo": "value"}]),
        ("fetch", "parsers", ["PDF"]),
        ("fetch", "parsers", ["pdf", "pdf"]),
        ("fetch", "parsers", ["pdf", ["do-not-echo"]]),
    ],
)
def test_firecrawl_explicit_options_reject_invalid_values(
    operation: str, field: str, value: object, enabled: bool
) -> None:
    fields = {field: value}
    interface: Literal["web", "fetch"] = "web" if operation == "search" else "fetch"
    endpoint = "search" if operation == "search" else "scrape"
    table = {
        "instances": [
            {
                "name": endpoint,
                "endpoint": endpoint,
                "interface": interface,
                "enabled": enabled,
                "extra_body": fields,
            }
        ]
    }
    registry = builtin_definitions()
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor({"providers": {"firecrawl": table}}, {}, catalog=registry)
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "providers.firecrawl.instances[0].extra_body" in str(caught.value)
    assert "do-not-echo" not in str(caught.value)
    policy = registry["firecrawl"].endpoints[endpoint].bindings[interface].policy
    assert policy is not None
    with pytest.raises(OptionError) as error:
        resolve_options(policy, {}, fields)
    assert "do-not-echo" not in str(error.value)


@pytest.mark.parametrize(
    "name",
    [name for name in _WEB_PROVIDERS if name != "firecrawl"],
)
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("search_limit", 10),
        ("search_highlights", True),
        ("scrape_formats", ["markdown"]),
        ("scrape_parsers", []),
    ],
)
def test_firecrawl_options_are_rejected_by_other_providers(
    name: str, field: str, value: object
) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor(
            {"providers": {name: {field: value}}},
            {},
        )
    assert caught.value.message == _unsupported_field(name, field)
