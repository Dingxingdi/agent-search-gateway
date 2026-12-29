import copy
import tomllib
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from agent_search_gateway import config
from agent_search_gateway.config import ResolvedConfig, resolve_config
from agent_search_gateway.config.declarations import ProviderDeclaration, parse_declarations
from agent_search_gateway.config.references import ResolvedProcessingPool
from agent_search_gateway.contracts.execution import AgentInvocation, LLMInvocation
from agent_search_gateway.contracts.instances import InstanceKey
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from tests.support.native_config import resolve_with_postprocessor


@pytest.mark.parametrize(
    ("parent", "extra", "path"),
    [
        ('protocol = "openai"', "", "protocol"),
        ('api_endpoint = "responses"', "", "api_endpoint"),
        ("", 'api_endpoint = "responses"', "instances[1].api_endpoint"),
    ],
)
def test_legacy_pair_requires_protocol_and_endpoint_on_every_row(
    parent: str, extra: str, path: str
) -> None:
    data = tomllib.loads(f"""
        [providers.primary]
        type = "llm"
        {parent}
        [[providers.primary.instances]]
        name = "first"
        interface = "web"
        protocol = "openai"
        endpoint = "responses"
        model = "PRIVATE"
        [[providers.primary.instances]]
        name = "second"
        interface = "processing"
        protocol = "openai"
        endpoint = "chat_completions"
        enabled = false
        {extra}
    """)
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, {})
    message = caught.value.message
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"providers.primary.{path}" in message
    assert "[[providers.primary.instances]]" in message
    assert "protocol and endpoint" in message
    assert "PRIVATE" not in message


def test_removed_global_default_points_to_explicit_processing_instances() -> None:
    data = tomllib.loads('[global_default_llm]\nmodel = "PRIVATE"')
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, {})
    assert "global_default_llm" in caught.value.message
    assert "[[providers.<name>.instances]]" in caught.value.message
    assert "fetch_llm" in caught.value.message
    assert "PRIVATE" not in caught.value.message


def test_llm_migration_escapes_control_characters_in_the_provider_name() -> None:
    data = tomllib.loads(r"""
        [providers."local\nmodel"]
        type = "llm"
        protocol = "PRIVATE"
    """)
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations(data, {})
    assert r"providers.local\nmodel.protocol" in caught.value.message
    assert "\n" not in caught.value.message
    assert "PRIVATE" not in caught.value.message


def test_one_llm_provider_accepts_distinct_instance_pairs() -> None:
    cases: list[tuple[str, str, str, str, dict[str, object], str]] = [
        ("web", "openai", "responses", "r", {"store": False}, "instructions"),
        ("processing", "openai", "chat_completions", "c", {"temperature": 0.2}, "messages"),
        ("academic", "anthropic", "messages", "a", {"max_tokens": 32}, "system"),
        ("fetch", "gemini", "interactions", "g", {"stream": False}, "system_instruction"),
    ]
    rows = [
        {
            "name": model,
            "interface": interface,
            "protocol": protocol,
            "endpoint": endpoint,
            "model": model,
            "extra_body": body,
        }
        for interface, protocol, endpoint, model, body, _ in cases
    ]
    data = {"providers": {"mixed": {"type": "llm", "instances": rows}}}
    (provider,) = parse_declarations(data, {})
    assert isinstance(provider, ProviderDeclaration)
    assert provider.kind == "llm" and provider.active
    for row, case in zip(provider.instances, cases, strict=True):
        interface, protocol, endpoint, model, body, protected = case
        assert (row.interface, row.protocol, row.endpoint) == (interface, protocol, endpoint)
        assert row.kind == "llm" and row.model == model
        assert row.invocation == LLMInvocation("mixed", model, body)
        assert row.policy is not None and (protected,) in row.policy.protected
        assert row.policy.required_defaults == (("max_tokens",) if endpoint == "messages" else ())


@pytest.mark.parametrize(
    ("fields", "errors"),
    [
        ({"protocol": "openai", "endpoint": "messages"}, ("protocol", "endpoint")),
        ({"protocol": "openai", "endpoint": "responses", "model": " "}, ("model",)),
        ({"protocol": "openai", "endpoint": "responses", "model": False}, ("model",)),
        ({"endpoint": "responses"}, ("protocol",)),
        ({"protocol": "openai"}, ("endpoint",)),
        ({"protocol": " ", "endpoint": "responses"}, ("protocol",)),
        ({"protocol": "openai", "endpoint": " "}, ("endpoint",)),
        ({"protocol": "openai", "endpoint": "responses", "interface": "resolve"}, ("interface",)),
    ],
)
def test_disabled_llm_validates_explicit_instance_fields(
    fields: dict[str, object], errors: tuple[str, ...]
) -> None:
    row = {"name": "shadow", "interface": "web", "enabled": False, **fields}
    with pytest.raises(ConfigFailure) as caught:
        parse_declarations({"providers": {"mixed": {"type": "llm", "instances": [row]}}}, {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    for field in errors:
        assert f"providers.mixed.instances[0].{field}" in caught.value.message


def test_disabled_llm_omits_model_and_required_defaults_without_invocation() -> None:
    row = {
        "name": "shadow",
        "interface": "processing",
        "protocol": "anthropic",
        "endpoint": "messages",
        "enabled": False,
    }
    data = {"providers": {"mixed": {"type": "llm", "instances": [row]}}}
    (provider,) = parse_declarations(data, {})
    assert isinstance(provider, ProviderDeclaration)
    (instance,) = provider.instances
    assert instance.model is None and instance.invocation is None
    assert instance.policy is not None and instance.policy.required_defaults == ("max_tokens",)


def test_named_llm_instances_with_same_model_own_independent_defaults() -> None:
    base = {"interface": "web", "model": "m", "protocol": "openai", "endpoint": "responses"}
    tools = [{"type": "web_search"}]
    rows = [
        {**base, "name": "tools", "extra_body": {"tools": tools}},
        {**base, "name": "plain", "extra_body": {"tools": []}},
    ]
    data = {"providers": {"mixed": {"type": "llm", "instances": rows}}}
    (provider,) = parse_declarations(data, {})
    assert isinstance(provider, ProviderDeclaration)
    first, second = provider.instances
    assert (first.key.instance, second.key.instance) == ("tools", "plain")
    tools.clear()
    invocation = first.invocation
    assert isinstance(invocation, LLMInvocation)
    supplied = invocation.extra_body["tools"]
    assert isinstance(supplied, list)
    supplied.append({"type": "private"})
    assert first.invocation == LLMInvocation("mixed", "m", {"tools": [{"type": "web_search"}]})
    assert second.invocation == LLMInvocation("mixed", "m", {"tools": []})


def test_same_model_has_separate_search_and_processing_defaults() -> None:
    from tests.support.instance_config import declare

    search_body = {"tools": [{"type": "web_search"}]}
    rows = [
        {
            "name": "web",
            "interface": "web",
            "protocol": "openai",
            "endpoint": "responses",
            "enabled": True,
            "model": "same",
            "extra_body": search_body,
        },
        {
            "name": "processing",
            "protocol": "openai",
            "endpoint": "responses",
            "enabled": True,
            "interface": "processing",
            "model": "same",
            "extra_body": {"tools": []},
        },
    ]
    table = {"type": "llm", "instances": rows}
    (provider,) = declare({"providers": {"primary": table}})
    assert provider.kind == "llm" and provider.active
    web, processing = provider.instances
    assert [(i.order, i.key.instance, i.interface, i.model) for i in provider.instances] == [
        (0, "web", "web", "same"),
        (1, "processing", "processing", "same"),
    ]
    assert all(
        i.kind == "llm" and (i.protocol, i.endpoint) == ("openai", "responses")
        for i in provider.instances
    )
    invocation = web.invocation
    assert isinstance(invocation, LLMInvocation)
    tools = invocation.extra_body["tools"]
    assert isinstance(tools, list)
    tools.append({"type": "request"})
    search_body["tools"].clear()
    assert web.defaults == {"tools": [{"type": "web_search"}]}
    assert processing.defaults == {"tools": []}


def _web_invocations(resolved: ResolvedConfig) -> tuple[LLMInvocation, ...]:
    return tuple(
        item
        for provider in resolved.providers
        for instance in provider.instances
        if instance.interface == "web" and isinstance(item := instance.invocation, LLMInvocation)
    )


def _processing_invocations(
    resolved: ResolvedConfig, pool: ResolvedProcessingPool
) -> tuple[LLMInvocation, ...]:
    instances = {item.key: item for provider in resolved.providers for item in provider.instances}
    invocations = []
    for key in pool.keys:
        instance = instances[key]
        assert instance.enabled and instance.interface == "processing"
        invocation = instance.invocation
        assert isinstance(invocation, LLMInvocation)
        invocations.append(invocation)
    return tuple(invocations)


def test_web_instances_opt_in_in_provider_declaration_order(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
        [providers.fetch]
        type = "llm"
        credentials = [{ api_url = "https://fetch.test", api_key_env = "FETCH" }]

        [[providers.fetch.instances]]
        name = "processing"
        protocol = "openai"
        endpoint = "chat_completions"
        interface = "processing"
        model = "fetch-only"
        enabled = true

        [providers.zeta]
        type = "llm"
        credentials = [{ api_url = "https://zeta.test", api_key_env = "ZETA" }]

        [providers.alpha]
        type = "llm"
        credentials = [{ api_url = "https://alpha.test", api_key_env = "ALPHA" }]

        [[providers.alpha.instances]]
        name = "web"
        interface = "web"
        protocol = "anthropic"
        endpoint = "messages"
        enabled = true
        model = "second"
        extra_body.max_tokens = 32

        [[providers.zeta.instances]]
        name = "web"
        interface = "web"
        protocol = "openai"
        endpoint = "responses"
        enabled = true
        model = "first"

        [fetch_llm]
        providers = [{ provider = "fetch", instance = "processing" }]

        [[providers.antigravity.credentials]]
        [[providers.antigravity.instances]]
        name = "web"
        interface = "web"
        enabled = true
        """,
        encoding="utf-8",
    )
    data = config.load_toml(path)
    original = copy.deepcopy(data)
    resolved = resolve_config(data, {}, {"FETCH": "a", "ZETA": "b", "ALPHA": "c"})
    assert _web_invocations(resolved) == (
        LLMInvocation("zeta", "first"),
        LLMInvocation("alpha", "second", {"max_tokens": 32}),
    )
    assert resolved.fetch_llm.public_pool.keys == (InstanceKey("fetch", "processing"),)
    assert resolved.providers[-1].instances[0].invocation == AgentInvocation("antigravity", None)
    assert data == original


@pytest.mark.parametrize(
    ("search", "suffix"),
    [
        pytest.param([{"model": "m"}], "", id="array"),
        pytest.param(None, "", id="null"),
        pytest.param("private-value", "", id="scalar"),
        pytest.param({"model": "m", "provider": "private-value"}, "", id="selector"),
        pytest.param({"model": "m", "private-value": 1}, "", id="unknown"),
        pytest.param({}, ".model", id="missing-model"),
        pytest.param({"model": " "}, ".model", id="blank-model"),
        pytest.param({"model": True}, ".model", id="invalid-model"),
        pytest.param({"model": "m", "extra_body": None}, ".extra_body", id="null-body"),
        pytest.param({"model": "m", "extra_body": []}, ".extra_body", id="array-body"),
    ],
)
def test_llm_instance_requires_one_complete_default(search: object, suffix: str) -> None:
    web = (
        {
            "name": "web",
            "interface": "web",
            "protocol": "openai",
            "endpoint": "chat_completions",
            "enabled": True,
            **search,
        }
        if isinstance(search, dict)
        else search
    )
    alias = {
        "type": "llm",
        "instances": [web],
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_with_postprocessor({"providers": {"main": alias}}, {})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.main.instances[0]{suffix}" in str(caught.value)
    assert "private-value" not in str(caught.value)


def test_search_requires_nonblank_parent_aliases() -> None:
    llm = {
        "type": "llm",
        "instances": [
            {
                "name": "web",
                "interface": "web",
                "protocol": "openai",
                "endpoint": "responses",
                "enabled": True,
                "model": "m",
            }
        ],
    }
    for name in (" ", ""):
        with pytest.raises(ConfigFailure, match="name must be non-empty"):
            resolve_with_postprocessor({"providers": {name: llm}}, {})


def test_llm_search_checks_the_instance_protocol() -> None:
    alias = {
        "type": "llm",
        "instances": [
            {
                "name": "web",
                "interface": "web",
                "protocol": "openai",
                "endpoint": "messages",
                "enabled": True,
                "model": "m",
            }
        ],
    }
    with pytest.raises(ConfigFailure, match=r"providers\.main.*protocol/endpoint"):
        resolve_with_postprocessor({"providers": {"main": alias}}, {})


def test_llm_search_owns_trusted_tools_without_reading_unused_aliases_or_fetch() -> None:
    body = {"tools": [{"type": "web_search"}], "vendor": {"mode": "configured"}}
    alias = {
        "type": "llm",
        "instances": [
            {
                "name": "web",
                "interface": "web",
                "protocol": "openai",
                "endpoint": "responses",
                "enabled": True,
                "model": "m",
                "extra_body": body,
            },
            _processor("common", "fetch", endpoint="responses"),
        ],
        "credentials": [{"api_url": "https://main.test", "api_key_env": "MAIN"}],
    }
    data = {
        "providers": {
            "ignored": {
                **alias,
                "instances": [
                    {
                        "name": "web",
                        "interface": "web",
                        "protocol": "openai",
                        "endpoint": "responses",
                        "enabled": False,
                    }
                ],
                "credentials": [{"api_key_env": "MISSING"}],
            },
            "main": alias,
        },
        "fetch_llm": {"providers": [{"provider": "main", "instance": "common"}]},
    }
    original = copy.deepcopy(data)
    resolved = resolve_config(data, {}, {"MAIN": "test"})
    assert not resolved.providers[0].active
    (item,) = _web_invocations(resolved)
    assert item == LLMInvocation("main", "m", body)
    assert not item.options_supplied
    tools = item.extra_body["tools"]
    assert isinstance(tools, list)
    tools[0]["type"] = "changed"
    assert data == original


@pytest.mark.parametrize("kind", ["llm", "agent"])
@pytest.mark.parametrize("count", [0, 1, 2])
def test_removed_search_lists_need_explicit_migration(kind: str, count: int) -> None:
    data = _config(search=False)
    entry = {"provider": "primary", "model": "private-model"}
    data[f"search_{kind}"] = {"providers": [entry] * count}
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    target = "<name>" if kind == "llm" else "antigravity"
    assert f"search_{kind} was removed. Migrate to [[providers.{target}.instances]]." in str(
        caught.value
    )
    assert "private-model" not in str(caught.value)


@pytest.mark.parametrize("kind", ["llm", "agent"])
def test_duplicate_search_table_is_a_parse_error(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "config.toml"
    name = "main" if kind == "llm" else "antigravity"
    path.write_text(f'[providers.{name}.web]\nmodel = "private-model"\n' * 2)
    with pytest.raises(ConfigFailure, match="failed to load config") as caught:
        config.load_toml(path)
    assert "private-model" not in str(caught.value)
    assert "removed" not in str(caught.value)


def _processor(name: str, model: str, **fields: object) -> dict[str, object]:
    return {
        "protocol": "openai",
        "endpoint": "chat_completions",
        "interface": "processing",
        "enabled": True,
        "name": name,
        "model": model,
        **fields,
    }


def _config(*, search: bool = True, fetch: bool = False) -> dict[str, object]:
    primary = [_processor("common", "fetch-model", extra_body={"scope": {"name": "fetch"}})]
    secondary = [
        _processor("common", "fetch-model", extra_body={"scope": {"name": "fetch"}}),
        _processor("judge", "judge-model", extra_body={"scope": {"name": "judge"}}),
    ]
    if search:
        primary.append(
            {
                "name": "web",
                "interface": "web",
                "protocol": "openai",
                "endpoint": "chat_completions",
                "enabled": True,
                "model": "search-one",
                "extra_body": {"entry": {"id": 1}},
            }
        )
        secondary.append(
            {
                "name": "web",
                "interface": "web",
                "protocol": "openai",
                "endpoint": "chat_completions",
                "enabled": True,
                "model": "global-model",
                "extra_body": {"scope": {"name": "global"}},
            }
        )
    if fetch:
        primary.append(_processor("reader", "read-model", interface="fetch"))
    aliases: dict[str, dict[str, object]] = {
        "primary": {
            "instances": primary,
            "type": "llm",
            "credentials": [
                {"api_url": "https://primary.example.test", "api_key_env": "LLM_A_ENV"}
            ],
        },
        "secondary": {
            "instances": secondary,
            "type": "llm",
            "credentials": [
                {
                    "api_url": "https://secondary.example.test",
                    "api_key_env": "LLM_B_ENV",
                    "max_concurrency": 4,
                }
            ],
        },
    }
    return {
        "providers": aliases,
        "fetch_llm": {
            "providers": [{"provider": "secondary", "instance": "common"}],
            "judge": {"providers": [{"provider": "secondary", "instance": "judge"}]},
            "safety": {},
            "content_clean": {"providers": [{"provider": "primary", "instance": "common"}]},
            "focus_summary": {},
        },
    }


def _environment() -> dict[str, str]:
    return {"LLM_A_ENV": "x", "LLM_B_ENV": "y"}


_STAGES = ("judge", "safety", "content_clean", "focus_summary")


def _native_config(protocol: str, endpoint: str, options: dict[str, object]) -> dict[str, object]:
    data = _config(search=False)
    alias = _primary(data)
    alias.update(use_proxy=False, credential_strategy="fill_first")
    credentials = alias["credentials"]
    assert isinstance(credentials, list)
    credentials[0].update(
        api_url="https://proxy.example.test/v1", max_concurrency=3, min_interval_seconds=0.25
    )
    aliases = data["providers"]
    assert isinstance(aliases, dict)
    aliases["secondary"]["instances"] = []
    alias["instances"] = [
        {
            "name": "web",
            "interface": "web",
            "protocol": protocol,
            "endpoint": endpoint,
            "enabled": True,
            "model": "arbitrary-model",
            "extra_body": options,
        },
        _processor(
            "common", "arbitrary-model", protocol=protocol, endpoint=endpoint, extra_body=options
        ),
    ]
    entry = {"provider": "primary", "instance": "common"}
    data["fetch_llm"] = {
        "provider_strategy": "fill_first",
        "providers": [entry],
        **{stage: {"providers": [entry]} for stage in _STAGES},
    }
    return data


@pytest.mark.parametrize(
    ("protocol", "endpoint", "options"),
    [
        ("openai", "chat_completions", {"temperature": 0.3}),
        ("openai", "responses", {"text": {"format": {"type": "text"}}}),
        ("anthropic", "messages", {"max_tokens": 5, "stop_sequences": ["end"]}),
        ("gemini", "interactions", {"generation_config": {"temperature": 0.5}}),
    ],
)
def test_native_pair_resolves_for_referenced_alias(
    protocol: str, endpoint: str, options: dict[str, object]
) -> None:
    data = _native_config(protocol, endpoint, options)
    aliases = data["providers"]
    assert isinstance(aliases, dict)
    aliases["secondary"]["instances"] = [
        {
            "name": "idle",
            "interface": "web",
            "protocol": "anthropic",
            "endpoint": "messages",
            "enabled": False,
        }
    ]
    resolved = resolve_config(data, {}, {"LLM_A_ENV": "test-identity"})
    provider, inactive = resolved.providers
    assert not inactive.active and not inactive.credentials
    assert {(i.protocol, i.endpoint) for i in provider.instances} == {(protocol, endpoint)}
    assert provider.use_proxy is False
    assert provider.credential_strategy == "fill_first"
    (credential,) = provider.http_credentials
    assert credential.api_key_env == "LLM_A_ENV"
    assert credential.api_key is not None
    assert credential.options["api_url"] == "https://proxy.example.test/v1"
    assert credential.max_concurrency == 3
    assert credential.rate_policy.min_interval_seconds == 0.25
    (first,) = _web_invocations(resolved)
    assert (first.provider, first.model, first.extra_body) == (
        "primary",
        "arbitrary-model",
        options,
    )
    pool = resolved.fetch_llm.public_pool
    assert pool.keys == (InstanceKey("primary", "common"),)
    (common,) = _processing_invocations(resolved, pool)
    assert first.extra_body is not common.extra_body
    assert common == first
    assert resolved.fetch_llm.public_pool.provider_strategy == "fill_first"
    for stage in _STAGES:
        stage_pool = getattr(resolved.fetch_llm, stage)
        assert stage_pool.keys == pool.keys
        assert _processing_invocations(resolved, stage_pool) == (first,)


@pytest.mark.parametrize("stage", ["", "judge"])
@pytest.mark.parametrize("invocation", [True, False])
@pytest.mark.parametrize("field", ["max_concurrency", "api_key_env", "private-key"])
def test_fetch_llm_rejects_unknown_fields(stage: str, invocation: bool, field: str) -> None:
    data = _config(search=False, fetch=True)
    table = data["fetch_llm"]
    assert isinstance(table, dict)
    path = "fetch_llm"
    if stage:
        table = table[stage]
        path += f".{stage}"
    if invocation:
        table = table["providers"][0]
        path += ".providers[0]"
    table[field] = "private-value"
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert path in caught.value.message
    assert "private" not in caught.value.message


def _assert_native_option_error(
    protocol: str, endpoint: str, options: dict[str, object], field: str
) -> None:
    data = _native_config(protocol, endpoint, options)
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.primary.instances[0].extra_body.{field}" in str(caught.value)
    assert "private-value" not in str(caught.value)


@pytest.mark.parametrize(
    ("protocol", "endpoint", "fields"),
    [
        ("openai", "responses", ("model", "input", "instructions")),
        ("anthropic", "messages", ("model", "messages", "system")),
        ("gemini", "interactions", ("model", "input", "system_instruction")),
    ],
)
@pytest.mark.parametrize("value", [None, "arbitrary-model", "private-value"])
def test_native_owned_fields_are_rejected(
    protocol: str, endpoint: str, fields: tuple[str, ...], value: object
) -> None:
    for field in fields:
        options = {"max_tokens": 5, field: value}
        _assert_native_option_error(protocol, endpoint, options, field)


@pytest.mark.parametrize("scope", ["fetch_llm", *[f"fetch_llm.{s}" for s in _STAGES]])
def test_native_options_validate_referenced_processing_instances(scope: str) -> None:
    data = _native_config("openai", "responses", {})
    fetch = data["fetch_llm"]
    assert isinstance(fetch, dict)
    table = fetch if scope == "fetch_llm" else fetch[scope.split(".")[1]]
    assert isinstance(table, dict)
    instances = _primary(data)["instances"]
    assert isinstance(instances, list)
    if scope == "fetch_llm":
        instances.append(_processor("valid", "shadowed", endpoint="responses", extra_body={}))
        for stage in _STAGES:
            fetch[stage]["providers"].append({"provider": "primary", "instance": "valid"})
    index = len(instances)
    instances.append(
        _processor(
            "invalid", "shadowed", endpoint="responses", extra_body={"input": "private-value"}
        )
    )
    table["providers"].append({"provider": "primary", "instance": "invalid"})
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.primary.instances[{index}].extra_body.input" in str(caught.value)
    assert "private-value" not in str(caught.value)


@pytest.mark.parametrize(
    ("protocol", "endpoint", "fields"),
    [
        ("openai", "responses", ("stream", "store", "background")),
        ("anthropic", "messages", ("stream",)),
        ("gemini", "interactions", ("stream", "store", "background")),
    ],
)
@pytest.mark.parametrize("value", [0, "private-value", None, True, False])
def test_native_flags_accept_only_literal_false(
    protocol: str, endpoint: str, fields: tuple[str, ...], value: object
) -> None:
    for field in fields:
        options = {"max_tokens": 5, field: value}
        if value is False:
            resolved = resolve_config(
                _native_config(protocol, endpoint, options), {}, _environment()
            )
            assert _web_invocations(resolved)[0].extra_body[field] is False
        else:
            _assert_native_option_error(protocol, endpoint, options, field)


@pytest.mark.parametrize(
    ("protocol", "endpoint", "fields"),
    [
        ("openai", "responses", ("conversation", "previous_response_id", "background_options")),
        ("gemini", "interactions", ("previous_interaction_id", "continuation_token", "agent")),
    ],
)
@pytest.mark.parametrize("value", [None, "private-value"])
def test_native_session_options_are_rejected_by_presence(
    protocol: str, endpoint: str, fields: tuple[str, ...], value: object
) -> None:
    for field in fields:
        _assert_native_option_error(protocol, endpoint, {field: value}, field)


@pytest.mark.parametrize(
    "options",
    [{}, *[{"max_tokens": value} for value in (None, 0, -1, True, False, 1.5, "private-value")]],
)
def test_messages_requires_positive_integer_output_budget(options: dict[str, object]) -> None:
    _assert_native_option_error("anthropic", "messages", options, "max_tokens")


@pytest.mark.parametrize("scope", ["fetch_llm", *[f"fetch_llm.{s}" for s in _STAGES]])
def test_messages_requires_budget_in_each_configured_pool(scope: str) -> None:
    data = _native_config("anthropic", "messages", {"max_tokens": 64})
    fetch = data["fetch_llm"]
    assert isinstance(fetch, dict)
    table = fetch[scope.split(".")[1]] if "." in scope else data[scope]
    assert isinstance(table, dict)
    instances = _primary(data)["instances"]
    assert isinstance(instances, list)
    instances.append(
        _processor("missing", "missing-budget", protocol="anthropic", endpoint="messages")
    )
    table["providers"][0] = {"provider": "primary", "instance": "missing"}
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert "providers.primary.instances[2].extra_body.max_tokens" in str(caught.value)


def test_unknown_native_invocation_reports_path_without_alias_value() -> None:
    data = _native_config("openai", "responses", {})
    fetch = data["fetch_llm"]
    assert isinstance(fetch, dict)
    fetch["providers"].append({"provider": "private-alias-value", "instance": "private-model"})
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "fetch_llm.providers[1] must reference an enabled LLM processing instance" in str(
        caught.value
    )
    assert "private-alias-value" not in str(caught.value)
    assert "private-model" not in str(caught.value)


@pytest.mark.parametrize("key", ["protocol", "endpoint"])
@pytest.mark.parametrize("fields", [{}, {"value": None}, {"value": ""}, {"value": 3}])
def test_native_pair_requires_both_nonempty_strings(key: str, fields: dict[str, object]) -> None:
    data = _native_config("openai", "responses", {})
    rows = _primary(data)["instances"]
    assert isinstance(rows, list)
    primary = rows[0]
    primary.pop(key)
    if fields:
        primary[key] = fields["value"]
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.primary.instances[0].{key}" in str(caught.value)


@pytest.mark.parametrize("public", [{}, {"providers": []}])
def test_stage_pools_can_supply_all_four_models_without_public_entries(
    public: dict[str, object],
) -> None:
    aliases = _config(search=False)["providers"]
    assert isinstance(aliases, dict)
    aliases["primary"]["instances"] = []
    aliases["secondary"]["instances"] = [_processor(stage, stage) for stage in _STAGES]
    aliases["secondary"]["instances"].append(_processor("reader", "read-model", interface="fetch"))
    data = {
        "providers": aliases,
        "fetch_llm": {
            **public,
            **{
                stage: {"providers": [{"provider": "secondary", "instance": stage}]}
                for stage in _STAGES
            },
        },
    }
    resolved = resolve_config(data, {}, _environment())
    assert not resolved.fetch_llm.public_pool.keys
    assert _web_invocations(resolved) == ()
    assert [provider.name for provider in resolved.providers if provider.active] == ["secondary"]
    for stage in _STAGES:
        pool = getattr(resolved.fetch_llm, stage)
        assert pool.keys == (InstanceKey("secondary", stage),)
        (member,) = _processing_invocations(resolved, pool)
        assert (member.provider, member.model, member.extra_body) == ("secondary", stage, {})


def test_fetch_strategies_belong_to_their_own_pools() -> None:
    data = {
        "providers": _config()["providers"],
        "fetch_llm": {
            "providers": [{"provider": "primary", "instance": "common"}],
            "provider_strategy": "fill_first",
            "safety": {"provider_strategy": "round_robin"},
            "content_clean": {"provider_strategy": "fill_first"},
        },
    }
    resolved = resolve_config(data, {}, _environment())
    assert resolved.fetch_llm.public_pool.provider_strategy == "fill_first"
    assert (
        resolved.fetch_llm.judge.provider_strategy
        == resolved.fetch_llm.safety.provider_strategy
        == "round_robin"
    )
    assert resolved.fetch_llm.content_clean.provider_strategy == "fill_first"


@pytest.mark.parametrize("missing", [None, *_STAGES])
def test_every_fetch_stage_needs_effective_candidates(missing: str | None) -> None:
    data = _config()
    _primary(data)["instances"] = [_processor(stage, stage) for stage in _STAGES]
    data["fetch_llm"] = {
        stage: {"providers": [{"provider": "primary", "instance": stage}]}
        for stage in _STAGES
        if missing is not None and stage != missing
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"fetch_llm.{missing or 'judge'}" in str(caught.value)
    assert "providers" in str(caught.value)


@pytest.mark.parametrize("stage", [None, *_STAGES])
def test_same_fetch_pool_rejects_duplicate_instance_references(stage: str | None) -> None:
    data = _config()
    _primary(data)["instances"] = [
        _processor("common", "m", extra_body={"private": "payload-marker"})
    ]
    member = {"provider": "primary", "instance": "common"}
    duplicates = {"providers": [member, dict(member)]}
    data["fetch_llm"] = duplicates if stage is None else {"providers": [member], stage: duplicates}
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    path = "fetch_llm" if stage is None else f"fetch_llm.{stage}"
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"{path}.providers[1] duplicates {path}.providers[0]" in str(caught.value)
    assert "payload-marker" not in str(caught.value)


@pytest.mark.parametrize("stage", [None, *_STAGES])
def test_processing_references_cannot_override_the_same_instance_body(stage: str | None) -> None:
    data = _config()
    member = {"provider": "primary", "instance": "common"}
    overrides = {"providers": [member, {**member, "extra_body": {"private": "payload-marker"}}]}
    data["fetch_llm"] = overrides if stage is None else {"providers": [member], stage: overrides}
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    path = "fetch_llm" if stage is None else f"fetch_llm.{stage}"
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"{path}.providers[1].extra_body was removed" in str(caught.value)
    assert "payload-marker" not in str(caught.value)


@pytest.mark.parametrize("scope", ["fetch_llm", "fetch_llm.judge"])
@pytest.mark.parametrize(
    ("entries", "suffix"),
    [
        (None, ""),
        ({}, ""),
        ("bad", ""),
        ([None], "[0]"),
        ([[]], "[0]"),
        *[
            ([{"instance": "common", **fields}], "[0].provider")
            for fields in (
                {},
                {"provider": ""},
                {"provider": " "},
                {"provider": True},
            )
        ],
        *[
            ([{"provider": "primary", **fields}], "[0].instance")
            for fields in (
                {},
                {"instance": ""},
                {"instance": " "},
                {"instance": 2},
            )
        ],
        *[
            ([{"provider": "primary", "instance": "common", "extra_body": value}], "[0].extra_body")
            for value in (None, ["bad"], "private-marker", False)
        ],
        *[
            ([{"provider": "primary", "model": value}], "[0].model was removed")
            for value in ("", " ", 2, "m")
        ],
    ],
)
def test_invalid_invocation_reports_field_without_values(
    scope: str, entries: object, suffix: str
) -> None:
    table = {"providers": entries}
    fetch: dict[str, object] = {"providers": [{"provider": "primary", "instance": "common"}]}
    data = {"providers": _config()["providers"], "fetch_llm": fetch}
    if scope == "fetch_llm.judge":
        fetch["judge"] = table
    else:
        data[scope] = table
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"{scope}.providers{suffix}" in str(caught.value)
    assert "private-marker" not in str(caught.value)


@pytest.mark.parametrize(
    "legacy", [{}, None, {"default_max_concurrency": 2}, {"extra_body": "private-marker"}]
)
def test_global_default_presence_requires_explicit_migration(legacy: object) -> None:
    data = _config()
    data["global_default_llm"] = legacy
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert (
        "global_default_llm was removed. Migrate to "
        '[[providers.<name>.instances]] with interface = "processing" '
        "and fetch_llm pools." in str(caught.value)
    )
    assert "private-marker" not in str(caught.value)


@pytest.mark.parametrize("stage", [None, *_STAGES])
@pytest.mark.parametrize(
    ("key", "value"),
    [("provider", ""), ("model", None), ("extra_body", {"private": "marker-value"})],
)
@pytest.mark.parametrize("mixed", [False, True])
def test_legacy_fetch_fields_require_migration_even_with_new_entries(
    stage: str | None, key: str, value: object, mixed: bool
) -> None:
    legacy: dict[str, object] = {key: value}
    if mixed:
        legacy["providers"] = [{"provider": "primary", "instance": "common"}]
    data = _config()
    fetch = data["fetch_llm"]
    assert isinstance(fetch, dict)
    if stage is None:
        data["fetch_llm"] = legacy
    else:
        fetch[stage] = legacy
    path = "fetch_llm" if stage is None else f"fetch_llm.{stage}"
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"{path}.{key} was removed. Configure an LLM processing instance" in str(caught.value)
    assert "reference it by provider and instance in the pool's providers array." in str(
        caught.value
    )
    assert "marker-value" not in str(caught.value)


def test_invocation_identity_and_extra_body_are_scoped_to_each_pool() -> None:
    nested = ["public"]
    public_body = {"nested": nested}
    stage_body = {"nested": ["stage"]}
    aliases = _config()["providers"]
    assert isinstance(aliases, dict)
    aliases["primary"]["instances"] = [
        {
            "name": "web",
            "interface": "web",
            "protocol": "openai",
            "endpoint": "chat_completions",
            "enabled": True,
            "model": "m",
            "extra_body": public_body,
        },
        _processor("common", "m", extra_body=public_body),
        _processor("Common", "M"),
        _processor("judge", "m", extra_body=stage_body),
    ]
    aliases["secondary"]["instances"] = [
        {
            "name": "web",
            "interface": "web",
            "protocol": "openai",
            "endpoint": "chat_completions",
            "enabled": True,
            "model": "m",
            "extra_body": stage_body,
        }
    ]
    aliases["Primary"] = aliases["primary"]
    data = {
        "providers": aliases,
        "fetch_llm": {
            "providers": [
                {"provider": "primary", "instance": "common"},
                {"provider": "primary", "instance": "Common"},
                {"provider": "Primary", "instance": "common"},
            ],
            "judge": {"providers": [{"provider": "primary", "instance": "judge"}]},
            "safety": {"providers": []},
        },
    }
    original = copy.deepcopy(data)
    resolved = resolve_config(data, {}, _environment())
    assert data == original
    assert resolved.fetch_llm.public_pool.keys == (
        InstanceKey("primary", "common"),
        InstanceKey("primary", "Common"),
        InstanceKey("Primary", "common"),
    )
    assert resolved.fetch_llm.judge.keys == (InstanceKey("primary", "judge"),)
    assert [
        (item.provider, item.model)
        for item in _processing_invocations(resolved, resolved.fetch_llm.public_pool)
    ] == [
        ("primary", "m"),
        ("primary", "M"),
        ("Primary", "m"),
    ]
    assert resolved.fetch_llm.safety.keys == resolved.fetch_llm.focus_summary.keys == ()
    assert resolved.fetch_llm.public_pool.provider_strategy == "round_robin"
    assert _processing_invocations(resolved, resolved.fetch_llm.judge)[0].extra_body == {
        "nested": ["stage"]
    }
    assert _processing_invocations(resolved, resolved.fetch_llm.public_pool)[1].extra_body == {}
    assert [item.extra_body for item in _web_invocations(resolved)] == [
        {"nested": ["public"]},
        {"nested": ["stage"]},
        {"nested": ["public"]},
    ]
    nested.append("changed")
    assert _processing_invocations(resolved, resolved.fetch_llm.public_pool)[0].extra_body == {
        "nested": ["public"]
    }
    assert _web_invocations(resolved)[0].extra_body == {"nested": ["public"]}
    assert (
        _web_invocations(resolved)[0].extra_body["nested"]
        is not _web_invocations(resolved)[2].extra_body["nested"]
    )


@pytest.mark.parametrize("stage", [None, *_STAGES])
@pytest.mark.parametrize("value", [None, True, 1, [], {}, "", "private-marker"])
def test_invalid_fetch_strategy_reports_its_pool(stage: str | None, value: object) -> None:
    fetch: dict[str, object] = {"providers": [{"provider": "primary", "instance": "common"}]}
    if stage is None:
        fetch["provider_strategy"] = value
    else:
        fetch[stage] = {"provider_strategy": value}
    data = {"providers": _config()["providers"], "fetch_llm": fetch}
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    path = "fetch_llm" if stage is None else f"fetch_llm.{stage}"
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"{path}.provider_strategy" in str(caught.value)
    assert "private-marker" not in str(caught.value)


@pytest.mark.parametrize("stage", [None, *_STAGES])
def test_fetch_only_alias_resolves_and_validates_every_credential(stage: str | None) -> None:
    aliases = _config(search=False)["providers"]
    assert isinstance(aliases, dict)
    aliases["secondary"]["credentials"].append(
        {"api_url": "https://backup.example.test", "api_key_env": "BACKUP_ENV"}
    )
    aliases["secondary"]["instances"] = [_processor("common", "m")]
    aliases["primary"]["instances"] = [_processor("reader", "read-model", interface="fetch")]
    if stage is not None:
        aliases["primary"]["instances"].append(_processor("common", "m"))
    only = {"providers": [{"provider": "secondary", "instance": "common"}]}
    fetch = (
        only
        if stage is None
        else {
            "providers": [{"provider": "primary", "instance": "common"}],
            stage: only,
        }
    )
    data = {"providers": aliases, "fetch_llm": fetch}
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert "providers.secondary.credentials[1].api_key_env" in str(caught.value)
    resolved = resolve_config(data, {}, {**_environment(), "BACKUP_ENV": "synthetic"})
    (provider,) = [item for item in resolved.providers if item.name == "secondary"]
    assert [item.api_key_env for item in provider.http_credentials] == ["LLM_B_ENV", "BACKUP_ENV"]


def test_llm_config_accepts_public_pool_and_explicit_search() -> None:
    data = _config(search=False)
    aliases = data["providers"]
    assert isinstance(aliases, dict)
    aliases["primary"]["instances"] = [
        {
            "name": "web",
            "interface": "web",
            "protocol": "openai",
            "endpoint": "chat_completions",
            "enabled": True,
            "model": "m-search",
        },
        _processor("common", "m-a"),
    ]
    aliases["secondary"]["instances"] = [_processor("common", "m-b")]
    data["fetch_llm"] = {
        "providers": [
            {"provider": "secondary", "instance": "common"},
            {"provider": "primary", "instance": "common"},
        ]
    }
    resolved = resolve_config(data, {}, _environment())

    assert [
        (item.provider, item.model)
        for item in _processing_invocations(resolved, resolved.fetch_llm.public_pool)
    ] == [
        ("secondary", "m-b"),
        ("primary", "m-a"),
    ]
    assert [(item.provider, item.model) for item in _web_invocations(resolved)] == [
        ("primary", "m-search")
    ]
    assert {provider.name for provider in resolved.providers} == {"primary", "secondary"}
    with pytest.raises(FrozenInstanceError):
        resolved.fetch_llm.public_pool.keys = ()  # type: ignore[misc]


def test_llm_config_preserves_independent_search_and_fetch_invocations() -> None:
    data = _config()
    original = copy.deepcopy(data)
    resolved = resolve_config(data, {}, _environment())

    assert [
        (provider.name, provider.credentials[0].max_concurrency) for provider in resolved.providers
    ] == [("primary", None), ("secondary", 4)]
    assert [invocation.provider for invocation in _web_invocations(resolved)] == [
        "primary",
        "secondary",
    ]
    assert [invocation.model for invocation in _web_invocations(resolved)] == [
        "search-one",
        "global-model",
    ]
    assert _web_invocations(resolved)[0].extra_body == {"entry": {"id": 1}}
    assert _web_invocations(resolved)[1].extra_body == {"scope": {"name": "global"}}

    (judge,) = _processing_invocations(resolved, resolved.fetch_llm.judge)
    (common,) = _processing_invocations(resolved, resolved.fetch_llm.public_pool)
    (clean,) = _processing_invocations(resolved, resolved.fetch_llm.content_clean)
    assert (judge.provider, judge.model, judge.extra_body) == (
        "secondary",
        "judge-model",
        {"scope": {"name": "judge"}},
    )
    assert (common.provider, common.model, common.extra_body) == (
        "secondary",
        "fetch-model",
        {"scope": {"name": "fetch"}},
    )
    assert (clean.provider, clean.model, clean.extra_body) == (
        "primary",
        "fetch-model",
        {"scope": {"name": "fetch"}},
    )
    assert resolved.fetch_llm.safety.keys == resolved.fetch_llm.focus_summary.keys == ()
    assert data == original
    aliases = data["providers"]
    assert isinstance(aliases, dict)
    aliases["secondary"]["instances"][2]["extra_body"]["scope"]["name"] = "mutated"
    assert _web_invocations(resolved)[1].extra_body == {"scope": {"name": "global"}}
    assert _web_invocations(resolved)[1].extra_body is not common.extra_body


def test_referenced_llm_alias_resolves_ordered_credentials() -> None:
    data = {
        "providers": {
            "primary": {
                "type": "llm",
                "instances": [
                    {
                        "name": "web",
                        "interface": "web",
                        "protocol": "openai",
                        "endpoint": "chat_completions",
                        "enabled": True,
                        "model": "search-model",
                    },
                    _processor("common", "global-model"),
                ],
                "credentials": [
                    {"api_url": "https://first.example.test", "api_key_env": "LLM_A_ENV"},
                    {
                        "api_url": "https://second.example.test",
                        "api_key_env": "LLM_B_ENV",
                        "max_concurrency": 4,
                        "rate_limits": [{"requests": 3, "period_seconds": 2}],
                        "min_interval_seconds": 0.5,
                    },
                ],
            },
        },
        "fetch_llm": {"providers": [{"provider": "primary", "instance": "common"}]},
    }
    original = copy.deepcopy(data)
    resolved = resolve_config(data, {}, _environment())
    assert len(resolved.providers) == 1
    provider = resolved.providers[0]
    assert provider.name == "primary"
    assert {(i.protocol, i.endpoint) for i in provider.instances} == {
        ("openai", "chat_completions")
    }
    first, second = provider.http_credentials
    assert [member.options["api_url"] for member in provider.http_credentials] == [
        "https://first.example.test",
        "https://second.example.test",
    ]
    assert [member.api_key_env for member in provider.http_credentials] == [
        "LLM_A_ENV",
        "LLM_B_ENV",
    ]
    assert first.api_key is not None and second.api_key is not None
    assert [first.api_key.reveal(), second.api_key.reveal()] == ["x", "y"]
    assert first.api_key is not second.api_key
    assert first.max_concurrency is None
    assert first.rate_policy.windows == ()
    assert first.rate_policy.min_interval_seconds is None
    assert second.max_concurrency == 4
    assert [(window.requests, window.period_seconds) for window in second.rate_policy.windows] == [
        (3, 2.0)
    ]
    assert second.rate_policy.min_interval_seconds == 0.5
    assert _web_invocations(resolved)[0].model == "search-model"
    assert (
        _processing_invocations(resolved, resolved.fetch_llm.public_pool)[0].provider
        == provider.name
    )
    assert (
        _processing_invocations(resolved, resolved.fetch_llm.public_pool)[0].model == "global-model"
    )
    assert data == original


def _primary(data: dict[str, object]) -> dict[str, object]:
    tables = data["providers"]
    assert isinstance(tables, dict)
    table = tables["primary"]
    assert isinstance(table, dict)
    return table


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, "round_robin"),
        ({"credential_strategy": "round_robin"}, "round_robin"),
        ({"credential_strategy": "fill_first"}, "fill_first"),
    ],
)
def test_llm_credential_strategy_defaults_and_valid_values(
    fields: dict[str, object], expected: str
) -> None:
    data = _config()
    _primary(data).update(fields)
    assert resolve_config(data, {}, _environment()).providers[0].credential_strategy == expected


@pytest.mark.parametrize("key", ["credentials_strategy", "max_concurency"])
def test_referenced_llm_alias_rejects_unknown_options(key: str) -> None:
    data = _config()
    _primary(data)[key] = "fill_first"

    with pytest.raises(ConfigFailure, match=r"providers.primary.*unknown") as caught:
        resolve_config(data, {}, _environment())

    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "fill_first" not in str(caught.value)


@pytest.mark.parametrize("value", ["fill_out", "unknown", "", None, True, 1, [], {}])
def test_llm_credential_strategy_rejects_invalid_values(value: object) -> None:
    data = _config()
    _primary(data)["credential_strategy"] = value
    with pytest.raises(ConfigFailure, match=r"providers.primary.credential_strategy"):
        resolve_config(data, {}, _environment())


@pytest.mark.parametrize(
    "key",
    [
        "api_url",
        "api_key_env",
        "api_key",
        "contact_email_env",
        "contact_email",
        "secret",
        "max_concurrency",
        "rate_limits",
        "min_interval_seconds",
        "default_max_concurrency",
    ],
)
@pytest.mark.parametrize("referenced", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
def test_llm_legacy_alias_fields_are_rejected(key: str, referenced: bool, mixed: bool) -> None:
    data = _config()
    table = (
        _primary(data)
        if referenced
        else {
            "type": "llm",
            "credentials": [{"api_key_env": "MISSING"}],
        }
    )
    if not referenced:
        tables = data["providers"]
        assert isinstance(tables, dict)
        tables["unused"] = table
    if not mixed:
        table.pop("credentials", None)
    table[key] = "[REDACTED_SECRET]"
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    alias = "primary" if referenced else "unused"
    assert f"providers.{alias}.{key}" in str(caught.value)
    target = {
        "api_key": "api_key_env",
        "secret": "api_key_env",
        "contact_email": "contact_email_env",
        "default_max_concurrency": "max_concurrency",
    }.get(key, key)
    assert f"is not allowed. Configure providers.{alias}.credentials[].{target} instead." in str(
        caught.value
    )
    assert "[REDACTED_SECRET]" not in str(caught.value)


def test_llm_legacy_category_default_is_rejected() -> None:
    data = _config()
    tables = data["providers"]
    assert isinstance(tables, dict)
    tables["default_max_concurrency"] = 2
    with pytest.raises(ConfigFailure, match=r"providers.default_max_concurrency.*removed"):
        resolve_config(data, {}, _environment())


@pytest.mark.parametrize("value", [None, [], {}, "bad", True, [None], [{}]])
def test_referenced_llm_credentials_require_nonempty_tables(value: object) -> None:
    data = _config()
    _primary(data)["credentials"] = value
    with pytest.raises(ConfigFailure, match=r"providers.primary.credentials"):
        resolve_config(data, {}, _environment())


@pytest.mark.parametrize(
    "key",
    [
        "model",
        "protocol",
        "api_endpoint",
        "use_proxy",
        "credentials",
        "credential_strategy",
        "default_max_concurrency",
        "api_key",
        "secret",
        "contact_email_env",
        "unknown",
    ],
)
def test_llm_credentials_reject_unknown_fields(key: str) -> None:
    data = _config()
    members = _primary(data)["credentials"]
    assert isinstance(members, list)
    members[0][key] = "[REDACTED_SECRET]"
    with pytest.raises(ConfigFailure, match=r"providers.primary.credentials\[0\]") as caught:
        resolve_config(data, {}, _environment())
    if key == "default_max_concurrency":
        assert "removed" in str(caught.value)


@pytest.mark.parametrize(
    "path",
    [
        ("providers", "primary", "instances", 1),
        ("fetch_llm",),
        ("fetch_llm", "providers", 0),
        ("fetch_llm", "judge", "providers", 0),
        *(("fetch_llm", stage) for stage in ("judge", "safety", "content_clean", "focus_summary")),
    ],
)
def test_llm_legacy_default_is_rejected_in_invocation_tables(path: tuple[str | int, ...]) -> None:
    data = _config()
    table: object = data
    for key in path:
        if isinstance(key, int):
            assert isinstance(table, list)
            table = table[key]
        else:
            assert isinstance(table, dict)
            table = table[key]
    assert isinstance(table, dict)
    table["default_max_concurrency"] = 2
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    if path[0] == "providers":
        assert "providers.primary.instances[1].default_max_concurrency is not allowed" in str(
            caught.value
        )
        assert "Configure providers.primary.credentials[].max_concurrency instead." in str(
            caught.value
        )
    else:
        location = "".join(f"[{k}]" if isinstance(k, int) else f".{k}" for k in path).lstrip(".")
        assert f"{location}.default_max_concurrency was removed" in str(caught.value)
        assert "configure explicit max_concurrency" in str(caught.value)


@pytest.mark.parametrize("index", [1, 2], ids=["judge", "web"])
@pytest.mark.parametrize(
    "body",
    [
        {"tools": [{"type": "web_search"}], "vendor": {"credentials": "configured"}},
        {"default_max_concurrency": 3, "credentials": "vendor-payload"},
        {"credentials": "vendor-payload"},
        {"default_max_concurrency": 3},
    ],
)
def test_llm_rejects_protected_defaults_before_pool_resolution(
    index: int, body: dict[str, object]
) -> None:
    data = _config()
    aliases = data["providers"]
    assert isinstance(aliases, dict)
    aliases["secondary"]["instances"][index]["extra_body"] = body
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"Invalid provider options at providers.secondary.instances[{index}].extra_body" in str(
        caught.value
    )
    assert "vendor-payload" not in str(caught.value)
    assert "configured" not in str(caught.value)


def test_llm_vendor_defaults_and_unused_provider_settings_are_independent() -> None:
    data = _config()
    tables = data["providers"]
    assert isinstance(tables, dict)
    vendor_body = {"limit": 3, "metadata": "vendor-payload"}
    tables["secondary"]["instances"][2]["extra_body"] = vendor_body
    tables["secondary"]["instances"][1]["extra_body"] = vendor_body
    tables["unused"] = {
        "type": "llm",
        "credentials": [{"api_key_env": "MISSING_ENV"}],
    }
    for key, value in (
        ("protocol", None),
        ("credential_strategy", "invalid"),
        ("use_proxy", None),
        ("unknown", True),
    ):
        original = tables["unused"]
        tables["unused"] = {**original, key: value}
        with pytest.raises(ConfigFailure, match="providers.unused"):
            resolve_config(data, {}, _environment())
        tables["unused"] = original
    resolved = resolve_config(data, {}, _environment())
    assert _web_invocations(resolved)[1].extra_body == vendor_body
    assert _processing_invocations(resolved, resolved.fetch_llm.judge)[0].extra_body == vendor_body
    assert [provider.name for provider in resolved.providers if provider.active] == [
        "primary",
        "secondary",
    ]


_INVALID_INTEGER_LIMITS: tuple[object, ...] = (
    None,
    0,
    -1,
    True,
    False,
    1.5,
    "2",
    [],
    {},
    float("nan"),
    float("inf"),
)
_INVALID_SECONDS_LIMITS: tuple[object, ...] = (
    None,
    0,
    -1,
    True,
    False,
    "2",
    [],
    {},
    float("nan"),
    float("inf"),
    float("-inf"),
    10**400,
)
_INVALID_WINDOW_CONTAINERS: tuple[object, ...] = (None, {}, "bad", True, [None], [[]])
_INVALID_EXPLICIT_LIMITS: list[tuple[str, object, str]] = [
    *(("max_concurrency", value, "max_concurrency") for value in _INVALID_INTEGER_LIMITS),
    *(("min_interval_seconds", value, "min_interval_seconds") for value in _INVALID_SECONDS_LIMITS),
    *(("rate_limits", value, "rate_limits") for value in _INVALID_WINDOW_CONTAINERS),
    ("rate_limits", [{}], "rate_limits[0].requests"),
    ("rate_limits", [{"requests": 1}], "rate_limits[0].period_seconds"),
    ("rate_limits", [{"requests": 1, "period_seconds": 1, "unknown": True}], "rate_limits[0]"),
    *(
        ("rate_limits", [{"requests": value, "period_seconds": 1}], "rate_limits[0].requests")
        for value in _INVALID_INTEGER_LIMITS
    ),
    *(
        ("rate_limits", [{"requests": 1, "period_seconds": value}], "rate_limits[0].period_seconds")
        for value in _INVALID_SECONDS_LIMITS
    ),
]


@pytest.mark.parametrize(("key", "value", "field"), _INVALID_EXPLICIT_LIMITS)
def test_llm_invalid_explicit_limits_report_credential_field_path(
    key: str, value: object, field: str
) -> None:
    data = _config()
    members = _primary(data)["credentials"]
    assert isinstance(members, list)
    members.append(
        {
            "api_url": "https://second.example.test/private-endpoint",
            "api_key_env": "LLM_B_ENV",
            key: value,
        }
    )
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.primary.credentials[1].{field}" in str(caught.value)
    assert "private-endpoint" not in str(caught.value)


@pytest.mark.parametrize("capacity", [False, True])
@pytest.mark.parametrize("window", [False, True])
@pytest.mark.parametrize("interval", [False, True])
def test_llm_credential_limits_are_independently_optional(
    capacity: bool, window: bool, interval: bool
) -> None:
    data = _config()
    members = _primary(data)["credentials"]
    assert isinstance(members, list)
    member = members[0]
    member["rate_limits"] = []
    if capacity:
        member["max_concurrency"] = 7
    if window:
        member["rate_limits"] = [{"requests": 2, "period_seconds": 3}]
    if interval:
        member["min_interval_seconds"] = 0.25
    resolved = resolve_config(data, {}, _environment()).providers[0].http_credentials[0]
    assert resolved.max_concurrency == (7 if capacity else None)
    assert [(rule.requests, rule.period_seconds) for rule in resolved.rate_policy.windows] == (
        [(2, 3.0)] if window else []
    )
    assert resolved.rate_policy.min_interval_seconds == (0.25 if interval else None)


@pytest.mark.parametrize("key", ["api_url", "api_key_env"])
@pytest.mark.parametrize("value", [None, "", " ", True, 1, [], {}])
def test_llm_credentials_require_endpoint_and_auth_strings(key: str, value: object) -> None:
    data = _config()
    members = _primary(data)["credentials"]
    assert isinstance(members, list)
    members[0][key] = value
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert f"providers.primary.credentials[0].{key}" in str(caught.value)


def test_referenced_llm_validates_each_credential_environment() -> None:
    data = _config()
    members = _primary(data)["credentials"]
    assert isinstance(members, list)
    members.append({"api_url": "https://second.example.test", "api_key_env": "MISSING_ENV"})
    with pytest.raises(ConfigFailure, match=r"providers.primary.credentials\[1\].api_key_env"):
        resolve_config(data, {}, _environment())


Mutator = Callable[[dict[str, object]], None]


def _missing_provider(data: dict[str, object]) -> None:
    fetch = data["fetch_llm"]
    assert isinstance(fetch, dict)
    providers = fetch["providers"]
    assert isinstance(providers, list)
    providers.append({"provider": "missing", "instance": "unknown-model"})


def _bad_protocol(data: dict[str, object]) -> None:
    providers = data["providers"]
    assert isinstance(providers, dict)
    primary = providers["primary"]
    assert isinstance(primary, dict)
    primary["instances"][0]["protocol"] = "anthropic"


def _bad_endpoint(data: dict[str, object]) -> None:
    providers = data["providers"]
    assert isinstance(providers, dict)
    primary = providers["primary"]
    assert isinstance(primary, dict)
    primary["instances"][0]["endpoint"] = "messages"


def _bad_concurrency(data: dict[str, object]) -> None:
    providers = data["providers"]
    assert isinstance(providers, dict)
    primary = providers["primary"]
    assert isinstance(primary, dict)
    credentials = primary["credentials"]
    assert isinstance(credentials, list)
    credentials[0]["max_concurrency"] = 0


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            _missing_provider,
            "fetch_llm.providers[1] must reference an enabled LLM processing instance",
        ),
        (_bad_protocol, "unsupported LLM provider protocol/endpoint"),
        (_bad_endpoint, "unsupported LLM provider protocol/endpoint"),
        (_bad_concurrency, "providers.primary.credentials[0].max_concurrency"),
    ],
)
def test_llm_config_rejects_invalid_referenced_provider(mutate: Mutator, message: str) -> None:
    data = _config()
    mutate(data)
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert message in str(caught.value)


def test_llm_config_allows_absent_search_tables() -> None:
    data = _config(search=False, fetch=True)
    resolved = resolve_config(data, {}, _environment())
    assert resolved.fetch_order == (InstanceKey("primary", "reader"),)
    assert _web_invocations(resolved) == ()


@pytest.mark.parametrize(
    "value",
    [None, False, 1, "synthetic_input_limit_sentinel", [], {"unknown": 1024}],
)
def test_input_limits_reject_non_tables_and_unknown_keys(value: object) -> None:
    data = _config()
    data["input_limits"] = value

    with pytest.raises(ConfigFailure, match="input_limits") as caught:
        resolve_config(data, {}, _environment())

    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "synthetic_input_limit_sentinel" not in str(caught.value)


@pytest.mark.parametrize("key", ["llm_request_body_bytes", "agent_prompt_bytes"])
@pytest.mark.parametrize(
    "value", [True, False, 0, -1, 1.5, "synthetic_input_limit_sentinel", None, [], {}]
)
def test_input_limits_reject_invalid_byte_budgets(key: str, value: object) -> None:
    data = _config()
    data["input_limits"] = {key: value}

    with pytest.raises(
        ConfigFailure, match=rf"input_limits\.{key} must be a positive integer"
    ) as caught:
        resolve_config(data, {}, _environment())

    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "synthetic_input_limit_sentinel" not in str(caught.value)


def test_input_limits_default_to_128_kib_llm_and_96_kib_agent() -> None:
    resolved = resolve_config(_config(), {}, _environment())

    assert hasattr(resolved, "input_limits"), "resolve_config must expose input byte budgets"
    assert resolved.input_limits.llm_request_body_bytes == 131072
    assert resolved.input_limits.agent_prompt_bytes == 98304


@pytest.mark.parametrize("limits", [{}, {"llm_request_body_bytes": 2048}])
def test_input_limits_default_when_constructing_resolved_config(
    limits: dict[str, object],
) -> None:
    data = _config()
    data["input_limits"] = limits
    resolved = resolve_config(data, {}, _environment())

    defaults = ResolvedConfig(
        resolved.providers, resolved.fetch_order, resolved.fetch_llm, resolved.retry
    )

    assert defaults.input_limits.llm_request_body_bytes == 131072
    assert defaults.input_limits.agent_prompt_bytes == 98304
    for key in ("llm_request_body_bytes", "agent_prompt_bytes"):
        with pytest.raises(FrozenInstanceError):
            setattr(defaults.input_limits, key, 1)


def test_input_limits_customize_llm_budget_without_changing_agent_default() -> None:
    data = _config()
    data["input_limits"] = {"llm_request_body_bytes": 2048}
    original = copy.deepcopy(data)

    resolved = resolve_config(data, {}, _environment())

    assert resolved.input_limits.llm_request_body_bytes == 2048
    assert resolved.input_limits.agent_prompt_bytes == 98304
    assert _web_invocations(resolved)[0].extra_body == {"entry": {"id": 1}}
    assert _processing_invocations(resolved, resolved.fetch_llm.judge)[0].extra_body == {
        "scope": {"name": "judge"}
    }
    assert data == original


@pytest.mark.parametrize(
    ("proxy_fields", "expected"),
    [({}, True), ({"use_proxy": True}, True), ({"use_proxy": False}, False)],
)
def test_llm_provider_use_proxy_defaults_and_boolean_values(
    proxy_fields: dict[str, object], expected: bool
) -> None:
    data = _config()
    tables = data["providers"]
    assert isinstance(tables, dict)
    for name in ("primary", "secondary"):
        table = tables[name]
        assert isinstance(table, dict)
        table.update(proxy_fields)
    resolved = resolve_config(data, {}, _environment())
    assert [provider.use_proxy for provider in resolved.providers] == [expected, expected]
    invocations = (
        *_web_invocations(resolved),
        *_processing_invocations(resolved, resolved.fetch_llm.public_pool),
        *_processing_invocations(resolved, resolved.fetch_llm.judge),
        *_processing_invocations(resolved, resolved.fetch_llm.safety),
        *_processing_invocations(resolved, resolved.fetch_llm.content_clean),
        *_processing_invocations(resolved, resolved.fetch_llm.focus_summary),
    )
    assert all("use_proxy" not in invocation.extra_body for invocation in invocations)
    assert _web_invocations(resolved)[0].extra_body == {"entry": {"id": 1}}
    assert _processing_invocations(resolved, resolved.fetch_llm.judge)[0].extra_body == {
        "scope": {"name": "judge"}
    }


@pytest.mark.parametrize("name", ["primary", "secondary"])
@pytest.mark.parametrize("value", ["false", "do-not-echo-proxy", 0, 1, None, [], {}, ()])
def test_llm_provider_use_proxy_is_strict_boolean(name: str, value: object) -> None:
    data = _config()
    tables = data["providers"]
    assert isinstance(tables, dict)
    table = tables[name]
    assert isinstance(table, dict)
    table["use_proxy"] = value
    with pytest.raises(ConfigFailure) as caught:
        resolve_config(data, {}, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"providers.{name}.use_proxy" in str(caught.value)
    assert "do-not-echo-proxy" not in str(caught.value)


@pytest.mark.parametrize("value", ["false", 0, 1, None, [], {}])
def test_unreferenced_llm_provider_use_proxy_is_still_validated(value: object) -> None:
    data = _config()
    tables = data["providers"]
    assert isinstance(tables, dict)
    tables["unused"] = {
        "type": "llm",
        "use_proxy": value,
    }
    with pytest.raises(ConfigFailure, match="providers.unused.use_proxy"):
        resolve_config(data, {}, _environment())


def test_llm_provider_use_proxy_and_credentials_are_frozen() -> None:
    data = _config()
    members = _primary(data)["credentials"]
    assert isinstance(members, list)
    members[0].update(api_url="https://provider.example.test", max_concurrency=7)
    provider = resolve_config(data, {}, _environment()).providers[0]
    (credential,) = provider.http_credentials
    assert credential.options["api_url"] == "https://provider.example.test"
    assert provider.credentials == (credential,)
    assert provider.credentials[0].max_concurrency == 7
    assert provider.use_proxy is True
    assert provider.credential_strategy == "round_robin"
    assert "https://provider.example.test" not in repr(provider)
    with pytest.raises(FrozenInstanceError):
        provider.use_proxy = False  # type: ignore[misc]
    with pytest.raises(TypeError):
        provider.http_credentials[0].options["api_url"] = "https://changed.example.test"  # type: ignore[index]
