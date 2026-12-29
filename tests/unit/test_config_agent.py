"""Agent configuration stays independent of LLM Search and Fetch pools."""

import copy
import tomllib
from dataclasses import FrozenInstanceError

import pytest

from agent_search_gateway.config import AgentCredential, ResolvedConfig, resolve_config
from agent_search_gateway.config.declarations import ProviderDeclaration, parse_declarations
from agent_search_gateway.contracts.execution import AgentInvocation
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from tests.unit.test_config_llm import (
    _INVALID_EXPLICIT_LIMITS,
    _config,
    _environment,
    _processing_invocations,
    _web_invocations,
)


@pytest.mark.parametrize(
    ("source", "field", "target"),
    [
        ("[providers.antigravity.web]", "web", "[[providers.antigravity.instances]]"),
        ("[providers.antigravity.model]", "model", "[[providers.antigravity.instances]]"),
        (
            '[[providers.antigravity.instances]]\ncommand = "PRIVATE"',
            "instances[0].command",
            "belongs in [[providers.antigravity.credentials]]",
        ),
    ],
)
def test_agent_removed_table_and_misplaced_process_setting(
    source: str, field: str, target: str
) -> None:
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(tomllib.loads(source), {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.antigravity.{field}" in caught.value.message
    assert target in caught.value.message
    assert "PRIVATE" not in caught.value.message


def test_named_agent_without_enabled_becomes_active() -> None:
    data = tomllib.loads("""
        [[providers.antigravity.credentials]]
        [[providers.antigravity.instances]]
        name = "general"
        interface = "web"

        [[providers.antigravity.instances]]
        name = "off"
        interface = "fetch"
        enabled = false
    """)
    original = copy.deepcopy(data)
    (provider,) = parse_declarations(data, {})
    assert isinstance(provider, ProviderDeclaration)
    assert provider.kind == "agent" and provider.active
    general, off = provider.instances
    assert general.enabled and general.invocation == AgentInvocation("antigravity", None)
    assert not off.enabled and off.invocation is None
    assert data == original


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("command", "agy --private"),
        ("command", "/opt/agy;private"),
        ("command", False),
        ("timeout_seconds", 0),
        ("max_concurrency", True),
        ("pass_env", ["NAME=private"]),
        ("min_interval_seconds", 0.1),
        ("rate_limits", []),
        ("type", "llm"),
        ("credentials", "private"),
        ("model", "private"),
        ("harness", "private"),
    ],
)
def test_agent_process_options_are_checked_without_active_instances(
    field: str, value: object
) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(_agent_data(**{field: value, "instances": []}), {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "providers.antigravity" in caught.value.message
    if field != "type":
        assert f"providers.antigravity.{field}" in caught.value.message
    if field not in {"type", "credentials", "model", "harness"}:
        assert "[[providers.antigravity.credentials]]" in caught.value.message
    assert "private" not in caught.value.message


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("model", " --private"),
        ("model", "m\nprivate"),
        ("model", ""),
        ("model", None),
        ("model", False),
        ("interface", "processing"),
        ("interface", "resolve"),
        ("interface", "private"),
        ("protocol", "openai"),
        ("endpoint", "responses"),
        ("extra_body", {}),
        ("command", "agy"),
        ("timeout_seconds", 1),
        ("pass_env", ["NAME"]),
        ("max_concurrency", 1),
        ("rate_limits", []),
        ("min_interval_seconds", 1),
    ],
)
def test_disabled_agent_validates_explicit_instance_fields(field: str, value: object) -> None:
    row = {"name": "off", "interface": "web", "enabled": False, field: value}
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations({"providers": {"antigravity": {"instances": [row]}}}, {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.antigravity.instances[0].{field}" in caught.value.message
    assert "private" not in caught.value.message


@pytest.mark.parametrize(
    ("search", "suffix"),
    [
        pytest.param([{}], "", id="array"),
        pytest.param(None, "", id="null"),
        pytest.param(False, "", id="scalar"),
        pytest.param({"provider": "private-value"}, "", id="selector"),
        pytest.param({"command": "private-value"}, "", id="command"),
        pytest.param({"extra_body": {}}, "", id="body"),
        pytest.param({"model": None}, ".model", id="null-model"),
        pytest.param({"model": False}, ".model", id="invalid-model"),
        pytest.param({"model": " "}, ".model", id="blank-model"),
        pytest.param({"model": "  --private-value"}, ".model", id="flag"),
        pytest.param({"model": "m\x00private-value"}, ".model", id="nul"),
        pytest.param({"model": "m\nprivate-value"}, ".model", id="newline"),
    ],
)
def test_agent_instance_accepts_only_one_optional_safe_model(search: object, suffix: str) -> None:
    if isinstance(search, dict):
        search = {"name": "web", "interface": "web", **search}
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(_agent_data(instances=[search]), {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.antigravity.instances[0]{suffix}" in str(caught.value)
    assert "private-value" not in str(caught.value)


def test_agent_declarations_bind_models_without_starting_a_process() -> None:
    from unittest.mock import patch

    table = {
        "credentials": [
            {
                "command": "/opt/Agent Tools/agy",
                "timeout_seconds": 12,
                "max_concurrency": 2,
                "pass_env": ["ALLOWED"],
            }
        ],
        "instances": [
            {"name": "papers", "interface": "academic"},
            {"name": "pages", "interface": "fetch", "model": " pinned "},
        ],
    }
    with patch("asyncio.create_subprocess_exec") as spawn, patch("subprocess.Popen") as popen:
        provider = resolve_config(_agent_data(**table), {}, _environment()).providers[-1]
        spawn.assert_not_called()
        popen.assert_not_called()
    assert provider.credentials == (AgentCredential("/opt/Agent Tools/agy", 12, ("ALLOWED",), 2),)
    papers, pages = provider.instances
    assert papers.invocation == AgentInvocation("antigravity")
    assert pages.invocation == AgentInvocation("antigravity", " pinned ")


def test_agent_instances_bind_optional_models_to_one_process_policy() -> None:
    table = {
        "credentials": [
            {
                "command": "/opt/my tools/agy",
                "timeout_seconds": 12,
                "pass_env": ["ALLOWED"],
                "max_concurrency": 2,
            }
        ],
        "instances": [
            {"name": "web", "interface": "web", "enabled": True},
            {"name": "academic", "enabled": True, "model": "same", "interface": "academic"},
            {"name": "fetch", "enabled": True, "model": "same", "interface": "fetch"},
            {"interface": "web", "enabled": True, "model": "same", "name": "another"},
        ],
    }
    provider = resolve_config(_agent_data(**table), {}, _environment()).providers[-1]
    assert provider.kind == "agent" and provider.active
    assert provider.credentials == (AgentCredential("/opt/my tools/agy", 12, ("ALLOWED",), 2),)
    assert [(i.key.instance, i.interface, i.model) for i in provider.instances] == [
        ("web", "web", None),
        ("academic", "academic", "same"),
        ("fetch", "fetch", "same"),
        ("another", "web", "same"),
    ]
    assert [i.invocation for i in provider.instances] == [
        AgentInvocation("antigravity", model) for model in (None, "same", "same", "same")
    ]


@pytest.mark.parametrize(
    ("table", "path"),
    [
        (
            {
                "instances": [
                    {"name": "web", "interface": "web", "enabled": False, "model": " --private"}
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
                        "enabled": False,
                        "model": "unsafe\x00private",
                    }
                ]
            },
            "instances[0].model",
        ),
        (
            {
                "instances": [
                    {"name": "web", "interface": "web", "enabled": False, "extra_body": {}}
                ]
            },
            "instances[0].extra_body",
        ),
        (
            {"instances": [{"name": "web", "enabled": False, "interface": "processing"}]},
            "instances[0].interface",
        ),
        (
            {"instances": [{"name": "web", "enabled": False, "interface": "resolve"}]},
            "instances[0].interface",
        ),
        (
            {
                "instances": [
                    {"name": "web", "interface": "web", "enabled": False, "command": "agy"}
                ]
            },
            "instances[0].command",
        ),
        ({"command": "agy --private"}, "command"),
        ({"command": "/opt/agy\x85private"}, "command"),
        ({"pass_env": ["GOOD", "NAME=private"]}, "pass_env"),
        ({"max_concurrency": True}, "max_concurrency"),
        ({"timeout_seconds": float("inf")}, "timeout_seconds"),
        ({"credentials": [None]}, "credentials[0]"),
        ({"harness": "private"}, "harness"),
    ],
)
def test_agent_instance_configuration_checks_disabled_fields(
    table: dict[str, object], path: str
) -> None:
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(_agent_data(**{"instances": [], **table}), {}, _environment())
    assert f"providers.antigravity.{path}" in str(caught.value)
    assert "private" not in str(caught.value)


def test_agent_interfaces_use_only_the_builtin_harness() -> None:
    data = _agent_data(
        instances=[
            {"name": "web", "interface": "web", "enabled": True, "model": " m "},
            {"name": "academic", "interface": "academic", "enabled": True},
        ]
    )
    provider = resolve_config(data, {}, _environment()).providers[-1]
    web, academic = provider.instances
    assert web.interface == "web" and web.invocation == AgentInvocation("antigravity", " m ")
    assert academic.interface == "academic" and academic.invocation == AgentInvocation(
        "antigravity"
    )
    assert provider.kind == "agent" and provider.name == "antigravity"
    for enabled in (True, False):
        with pytest.raises(ConfigFailure, match="providers.antigravity.harness"):
            resolve_config(
                _agent_data(
                    harness="unknown",
                    instances=[{"name": "web", "interface": "web", "enabled": enabled}],
                ),
                {},
                _environment(),
            )


def _agent(config: ResolvedConfig) -> AgentCredential:
    provider = config.providers[-1]
    assert provider.name == "antigravity" and provider.kind == "agent"
    (member,) = provider.credentials
    assert isinstance(member, AgentCredential)
    return member


def test_resolve_config_builds_independent_agent_invocations() -> None:
    data = _agent_data(
        instances=[
            {"name": "web", "interface": "web", "enabled": True},
            {"name": "academic", "interface": "academic", "enabled": True, "model": " pinned "},
        ],
        credentials=[
            {
                "command": "/opt/Agent Tools/agy",
                "max_concurrency": 2,
                "timeout_seconds": 540,
                "pass_env": ["HARNESS_SETTING"],
            }
        ],
    )
    original = copy.deepcopy(data)
    resolved = resolve_config(data, {}, _environment())
    provider = resolved.providers[-1]
    web, academic = provider.instances
    assert web.interface == "web" and web.invocation == AgentInvocation("antigravity")
    assert academic.interface == "academic" and academic.invocation == AgentInvocation(
        "antigravity", " pinned "
    )
    first = _agent(resolve_config(_agent_data(), {}, _environment()))
    second = _agent(resolved)
    assert (first.command, first.max_concurrency, first.timeout_seconds, first.pass_env) == (
        "agy",
        None,
        300.0,
        (),
    )
    assert (second.command, second.max_concurrency, second.timeout_seconds, second.pass_env) == (
        "/opt/Agent Tools/agy",
        2,
        540.0,
        ("HARNESS_SETTING",),
    )
    assert _web_invocations(resolved)[1].model == "global-model"
    assert _web_invocations(resolved)[0].extra_body == {"entry": {"id": 1}}
    assert data == original


@pytest.mark.parametrize("agent_enabled", [False, True])
@pytest.mark.parametrize("llm_enabled", [False, True])
def test_search_namespaces_are_independently_optional(
    agent_enabled: bool,
    llm_enabled: bool,
) -> None:
    data = _config(search=llm_enabled, fetch=not (llm_enabled or agent_enabled))
    if agent_enabled:
        tables = data["providers"]
        assert isinstance(tables, dict)
        tables["antigravity"] = {
            "credentials": [{}],
            "instances": [{"name": "web", "interface": "web", "enabled": True}],
        }
    resolved = resolve_config(data, {}, _environment())
    assert (
        any(
            p.kind == "agent" and any(i.enabled and i.interface == "web" for i in p.instances)
            for p in resolved.providers
        )
        is agent_enabled
    )
    assert bool(_web_invocations(resolved)) is llm_enabled
    pools = resolved.fetch_llm
    assert pools.judge.keys == (InstanceKey("secondary", "judge"),)
    assert pools.content_clean.keys == (InstanceKey("primary", "common"),)
    assert pools.safety.keys == pools.focus_summary.keys == ()
    assert pools.public_pool.keys == (InstanceKey("secondary", "common"),)
    assert _processing_invocations(resolved, pools.judge)[0].model == "judge-model"
    assert _processing_invocations(resolved, pools.content_clean)[0].model == "fetch-model"
    assert _processing_invocations(resolved, pools.public_pool)[0].model == "fetch-model"
    if agent_enabled:
        assert resolved.providers[-1].instances[0].invocation == AgentInvocation("antigravity")


def test_agent_config_without_search_is_inactive() -> None:
    data = _agent_data(instances=[{"name": "web", "interface": "web", "enabled": False}])
    resolved = resolve_config(data, {}, _environment())
    provider = resolved.providers[-1]
    assert provider.name == "antigravity"
    (disabled,) = provider.instances
    assert not provider.active and not disabled.enabled
    assert disabled.invocation is None


def _agent_data(**provider_values: object) -> dict[str, object]:
    data = _config()
    tables = data["providers"]
    assert isinstance(tables, dict)
    tables["antigravity"] = {
        "instances": [{"name": "web", "interface": "web", "enabled": True}],
        "credentials": [{}],
        **provider_values,
    }
    return data


@pytest.mark.parametrize(
    ("limits", "llm_bytes", "agent_bytes"),
    [
        ({"agent_prompt_bytes": 1024}, 131072, 1024),
        ({"llm_request_body_bytes": 2048, "agent_prompt_bytes": 1024}, 2048, 1024),
        ({"llm_request_body_bytes": 1, "agent_prompt_bytes": 1}, 1, 1),
    ],
)
def test_input_limits_customize_agent_budget_independently(
    limits: dict[str, object], llm_bytes: int, agent_bytes: int
) -> None:
    data = _agent_data()
    data["input_limits"] = limits
    original = copy.deepcopy(data)

    resolved = resolve_config(data, {}, _environment())

    assert resolved.input_limits.llm_request_body_bytes == llm_bytes
    assert resolved.input_limits.agent_prompt_bytes == agent_bytes
    assert _agent(resolved).command == "agy"
    assert resolved.providers[-1].instances[0].invocation == AgentInvocation("antigravity")
    assert _web_invocations(resolved)[0].extra_body == {"entry": {"id": 1}}
    assert data == original


def test_agent_limits_are_optional_on_an_empty_member() -> None:
    config = resolve_config(_agent_data(), {}, _environment())
    provider = _agent(config)
    assert provider.max_concurrency is None
    assert provider.rate_policy.windows == ()
    assert provider.rate_policy.min_interval_seconds is None
    assert not hasattr(provider, "credentials")


@pytest.mark.parametrize("capacity", [False, True])
@pytest.mark.parametrize("window", [False, True])
@pytest.mark.parametrize("interval", [False, True])
def test_agent_limits_are_independently_optional(
    capacity: bool, window: bool, interval: bool
) -> None:
    fields: dict[str, object] = {"rate_limits": []}
    if capacity:
        fields["max_concurrency"] = 7
    if window:
        fields["rate_limits"] = [{"requests": 2, "period_seconds": 3}]
    if interval:
        fields["min_interval_seconds"] = 0.25
    provider = _agent(resolve_config(_agent_data(credentials=[fields]), {}, _environment()))
    assert provider.max_concurrency == (7 if capacity else None)
    assert [(rule.requests, rule.period_seconds) for rule in provider.rate_policy.windows] == (
        [(2, 3.0)] if window else []
    )
    assert provider.rate_policy.min_interval_seconds == (0.25 if interval else None)


@pytest.mark.parametrize("level", ["category", "alias", "unused"])
def test_agent_legacy_default_max_concurrency_is_rejected(level: str) -> None:

    data = _agent_data()
    group = data["providers"]
    assert isinstance(group, dict)
    if level == "category":
        group["default_max_concurrency"] = 1
        path = "providers.default_max_concurrency"
    else:
        group["antigravity"] = {
            "default_max_concurrency": 1,
            "instances": [{"name": "web", "interface": "web", "enabled": level == "alias"}],
        }
        path = "providers.antigravity.default_max_concurrency"
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert path in str(caught.value)
    assert "removed" in str(caught.value)


@pytest.mark.parametrize("referenced", [False, True])
@pytest.mark.parametrize(
    "key",
    [
        "credentials",
        "credential_strategy",
        "use_proxy",
        "api_url",
        "api_key_env",
        "api_key",
        "contact_email_env",
        "contact_email",
        "secret",
    ],
)
def test_agent_rejects_http_fields_and_invalid_credential_settings(
    key: str, referenced: bool
) -> None:

    data = _agent_data()
    group = data["providers"]
    assert isinstance(group, dict)
    group["antigravity"] = {
        "instances": [{"name": "web", "interface": "web", "enabled": referenced}],
        key: "private-auth-value",
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert f"providers.antigravity.{key}" in str(caught.value)
    assert "private-auth-value" not in str(caught.value)


@pytest.mark.parametrize(("key", "value", "field"), _INVALID_EXPLICIT_LIMITS)
def test_agent_invalid_explicit_limits_report_alias_field_path(
    key: str, value: object, field: str
) -> None:

    with pytest.raises(ConfigFailure) as caught:
        resolve_config(_agent_data(credentials=[{key: value}]), {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.antigravity.credentials[0].{field}" in str(caught.value)


def test_agent_legacy_default_is_rejected_in_search_instances() -> None:
    data = _agent_data(
        instances=[
            {"name": "web", "interface": "web", "enabled": False, "default_max_concurrency": 1}
        ]
    )
    path = "providers.antigravity.instances[0].default_max_concurrency"
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert path in str(caught.value)
    assert "removed" in str(caught.value)


def test_agent_config_rejects_unknown_harness() -> None:

    with pytest.raises(ConfigFailure) as caught:
        resolve_config(_agent_data(harness="unknown"), {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("harness", ""),
        ("harness", 1),
        ("command", ""),
        ("command", 1),
        ("command", "agy --flag"),
        ("command", "/opt/agy --flag"),
        ("command", "agy | tee"),
        ("command", "agy;echo secret"),
        ("command", "/opt/agy\n"),
        ("command", "$(agy)"),
        ("command", "`agy`"),
        ("command", "/opt/$HOME/agy"),
        ("command", "/opt/agy > out"),
        ("max_concurrency", 0),
        ("max_concurrency", -1),
        ("max_concurrency", True),
        ("max_concurrency", 1.5),
        ("timeout_seconds", False),
        ("timeout_seconds", True),
        ("timeout_seconds", None),
        ("timeout_seconds", "3600"),
        ("timeout_seconds", -0.5),
        ("timeout_seconds", float("nan")),
        ("timeout_seconds", float("inf")),
        ("timeout_seconds", float("-inf")),
        ("timeout_seconds", 0),
        ("timeout_seconds", -1),
        ("pass_env", "NAME"),
        ("pass_env", [1]),
        ("pass_env", [""]),
        ("pass_env", ["X=secret"]),
        ("pass_env", ["1BAD"]),
        ("pass_env", ["A-B"]),
        ("extra_body", {}),
        ("api_key", "secret-value"),
        *[
            (key, "secret-value")
            for key in (
                "type",
                "use_proxy",
                "api_key_env",
                "contact_email_env",
                "api_url",
                "protocol",
                "endpoint",
                "model",
            )
        ],
    ],
)
def test_agent_config_rejects_invalid_member_fields(key: str, value: object) -> None:

    with pytest.raises(ConfigFailure) as caught:
        resolve_config(_agent_data(credentials=[{key: value}]), {}, _environment())
    assert f"providers.antigravity.credentials[0].{key}" in caught.value.message
    assert "secret-value" not in str(caught.value)


@pytest.mark.parametrize(
    "entry",
    [
        None,
        "agent",
        [],
        {"provider": ""},
        {"provider": 1},
        {"provider": "unknown"},
        *({"model": value} for value in ("", " ", None, True, 1, ["bad"])),
        {"extra_body": {}},
    ],
)
def test_agent_config_rejects_invalid_invocation(entry: object) -> None:

    if isinstance(entry, dict):
        entry = {"name": "web", "interface": "web", **entry}
    data = _agent_data(instances=[entry])
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert "providers.antigravity.instances[0]" in str(caught.value)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("search_agent", None),
        ("search_agent", []),
        ("search_agent", {"providers": {}}),
        ("search_agent", {"providers": None}),
        ("search_agent", {"unknown": True}),
        ("agent_providers", []),
        ("agent_providers", {"agent": {"search": {}}}),
    ],
)
def test_agent_config_rejects_invalid_namespace(key: str, value: object) -> None:

    data = _agent_data()
    data[key] = value
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert f"{key} was removed" in str(caught.value)
    assert "[[providers.antigravity.instances]]" in str(caught.value)


def test_agent_timeout_has_no_gateway_upper_bound() -> None:
    config = resolve_config(
        _agent_data(credentials=[{"timeout_seconds": 3600}]), {}, _environment()
    )
    assert _agent(config).timeout_seconds == 3600


@pytest.mark.parametrize("timeout", [0.5, 300, 540, 540.1, 3600, 7200])
@pytest.mark.parametrize("concurrency", [1, 2])
def test_agent_valid_numeric_boundaries(timeout: float, concurrency: int) -> None:
    data = _agent_data(
        credentials=[
            {"timeout_seconds": timeout, "max_concurrency": concurrency, "pass_env": ["_OK", "A2"]}
        ]
    )
    config = resolve_config(data, {}, _environment())
    assert _agent(config).timeout_seconds == timeout
    assert _agent(config).max_concurrency == concurrency


def test_agent_search_requires_effective_fetch_coverage_for_every_stage() -> None:

    data = _agent_data()
    fetch = data["fetch_llm"]
    assert isinstance(fetch, dict)
    assert resolve_config(data, {}, _environment()).fetch_llm.public_pool.keys == (
        InstanceKey("secondary", "common"),
    )
    fetch.pop("providers")
    with pytest.raises(ConfigFailure, match=r"fetch_llm\.safety"):
        resolve_config(data, {}, _environment())


def test_agent_binds_ordered_credentials_with_independent_defaults() -> None:
    member = {
        "command": "/opt/Agent Tools/agy",
        "timeout_seconds": 12.5,
        "pass_env": ["OPTIONAL_NAME"],
        "max_concurrency": 2,
        "min_interval_seconds": 0.25,
        "rate_limits": [{"requests": 3, "period_seconds": 10}],
    }
    data = _agent_data(credential_strategy="round_robin", credentials=[{}, member])
    provider = resolve_config(data, {}, _environment()).providers[-1]

    assert provider.kind == "agent"
    assert provider.credential_strategy == "round_robin"
    first, second = provider.credentials
    assert isinstance(first, AgentCredential) and isinstance(second, AgentCredential)
    assert first.command == "agy" and first.timeout_seconds == 300
    assert first.pass_env == () and first.max_concurrency is None
    assert first.rate_policy.windows == () and first.rate_policy.min_interval_seconds is None
    assert second.command == "/opt/Agent Tools/agy" and second.timeout_seconds == 12.5
    assert second.pass_env == ("OPTIONAL_NAME",) and second.max_concurrency == 2
    assert second.rate_policy.min_interval_seconds == 0.25
    (window,) = second.rate_policy.windows
    assert (window.requests, window.period_seconds) == (3, 10)
    with pytest.raises(FrozenInstanceError):
        second.command = "other"  # type: ignore[misc]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "command",
    ["AGY_PROFILE=demo /opt/agy", "/opt/agy *", "/opt/agy ?", "/opt/agy *.txt", "/opt/agy [ab]"],
)
def test_agent_rejects_shell_syntax_in_command_paths(command: str, enabled: bool) -> None:
    data = _agent_data(
        instances=[{"name": "web", "interface": "web", "enabled": enabled}],
        credentials=[{"command": command}],
    )
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert "providers.antigravity.credentials[0].command" in caught.value.message
    assert command not in caught.value.message


def test_disabled_agent_member_still_validates_pass_env() -> None:
    data = _agent_data(
        instances=[{"name": "web", "interface": "web", "enabled": False}],
        credentials=[{}, {"pass_env": ["NAME=private"]}],
    )
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert "providers.antigravity.credentials[1].pass_env" in caught.value.message
    assert "private" not in caught.value.message


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_agent_root_migration_lists_all_six_fields_once(mixed: bool, enabled: bool) -> None:
    from agent_search_gateway.config.resolve import collect_config

    old = {
        "command": "/PRIVATE",
        "timeout_seconds": 10,
        "pass_env": ["PRIVATE"],
        "max_concurrency": 1,
        "min_interval_seconds": 2,
        "rate_limits": [],
    }
    data = _agent_data(
        **old,
        credentials=[{}] if mixed else [],
        instances=[{"interface": "web", "name": "web", "enabled": enabled}],
    )
    original = copy.deepcopy(data)
    result = collect_config(data, {}, _environment())
    assert data == original
    assert len(result.issues) == 1
    (issue,) = result.issues
    assert result.config is None and "PRIVATE" not in issue.message
    for field in old:
        assert issue.message.count(f"providers.antigravity.{field}") == 1
    assert issue.message.count("[[providers.antigravity.credentials]]") == 1
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.message == issue.message


@pytest.mark.parametrize("empty", [False, True])
def test_active_agent_requires_an_explicit_member(empty: bool) -> None:
    data = _agent_data()
    tables = data["providers"]
    assert isinstance(tables, dict)
    row = {"interface": "web", "name": "web", "enabled": False}
    tables["antigravity"] = {"instances": [row]}
    if empty:
        tables["antigravity"]["credentials"] = []
    assert not resolve_config(data, {}, _environment()).providers[-1].active
    row["enabled"] = True
    with pytest.raises(ConfigFailure, match=r"providers\.antigravity\.credentials"):
        resolve_config(data, {}, _environment())


@pytest.mark.parametrize("location", ["credentials", "instances"])
def test_agent_strategy_is_provider_scoped(location: str) -> None:
    data = _agent_data(credentials=[{}, {}], credential_strategy="fill_first")
    assert (
        resolve_config(data, {}, _environment()).providers[-1].credential_strategy == "fill_first"
    )
    tables = data["providers"]
    assert isinstance(tables, dict)
    tables["antigravity"][location][0]["credential_strategy"] = "round_robin"
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert f"providers.antigravity.{location}[0].credential_strategy" in caught.value.message
    assert "belongs in providers.antigravity." in caught.value.message


def test_invalid_enabled_agent_row_still_requires_credentials() -> None:
    from agent_search_gateway.config.resolve import collect_config

    result = collect_config(
        _agent_data(credentials=[], instances=[{"interface": "web"}]), {}, _environment()
    )
    assert [issue.path for issue in result.issues] == [
        "providers.antigravity.instances[0].name",
        "providers.antigravity.credentials",
    ]


def test_agent_member_issues_keep_source_order_and_original_indices() -> None:
    from agent_search_gateway.config.resolve import collect_config

    invalid = {
        "max_concurrency": False,
        "timeout_seconds": 0,
        "pass_env": ["PRIVATE=value"],
        "command": "agy --PRIVATE",
        "api_url": "PRIVATE",
        "min_interval_seconds": -1,
    }
    data = _agent_data(credentials=[{}, invalid, None, {"timeout_seconds": False}])
    result = collect_config(data, {}, _environment())
    prefix = "providers.antigravity.credentials"
    assert result.config is None
    assert [issue.path for issue in result.issues] == [
        *(f"{prefix}[1].{key}" for key in invalid),
        f"{prefix}[2]",
        f"{prefix}[3].timeout_seconds",
    ]
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.message == result.issues[0].message
    assert "PRIVATE" not in repr(result.issues)
