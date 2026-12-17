import copy
from collections.abc import Callable
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from agent_search_gateway import config
from agent_search_gateway.config import resolve_config, resolve_llm_config
from agent_search_gateway.errors import ConfigFailure, ErrorCode
from agent_search_gateway.models import AgentInvocation, LLMInvocation
from agent_search_gateway.providers.registry import ProviderRegistry


def test_alias_search_tables_opt_in_once_in_declaration_order(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
        [llm_providers.fetch]
        protocol = "openai"
        api_endpoint = "chat_completions"

        [llm_providers.zeta]
        protocol = "openai"
        api_endpoint = "responses"

        [llm_providers.alpha]
        protocol = "anthropic"
        api_endpoint = "messages"

        [llm_providers.alpha.search]
        model = "second"
        extra_body.max_tokens = 32

        [llm_providers.zeta.search]
        model = "first"

        [fetch_llm]
        providers = [{ provider = "fetch", model = "fetch-only" }]

        [agent_providers.alpha]
        harness = "antigravity"
        [agent_providers.alpha.search]
        """,
        encoding="utf-8",
    )
    data = config.load_toml(path)
    original = copy.deepcopy(data)
    assert hasattr(config, "_llm_search_invocations")
    assert hasattr(config, "_agent_search_invocations")
    assert config._llm_search_invocations(data) == (
        LLMInvocation("zeta", "first"),
        LLMInvocation("alpha", "second", {"max_tokens": 32}),
    )
    assert config._agent_search_invocations(data) == (AgentInvocation("alpha", None),)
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
def test_llm_alias_requires_one_complete_default(search: object, suffix: str) -> None:
    alias = {"protocol": "openai", "api_endpoint": "chat_completions", "search": search}
    with pytest.raises(ConfigFailure) as caught:
        config._llm_search_invocations({"llm_providers": {"main": alias}})
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"llm_providers.main.search{suffix}" in str(caught.value)
    assert "private-value" not in str(caught.value)


def test_search_requires_nonblank_parent_aliases() -> None:
    llm = {"protocol": "openai", "api_endpoint": "responses", "search": {"model": "m"}}
    agent = {"harness": "antigravity", "search": {}}
    with pytest.raises(ConfigFailure, match="llm_providers"):
        config._llm_search_invocations({"llm_providers": {" ": llm}})
    with pytest.raises(ConfigFailure, match="agent_providers"):
        config._agent_search_invocations({"agent_providers": {"": agent}})


def test_llm_search_checks_the_parent_protocol() -> None:
    alias = {"protocol": "openai", "api_endpoint": "messages", "search": {"model": "m"}}
    with pytest.raises(ConfigFailure, match=r"llm_providers\.main.*protocol/endpoint"):
        config._llm_search_invocations({"llm_providers": {"main": alias}})


def test_llm_search_owns_trusted_tools_without_reading_unused_aliases_or_fetch() -> None:
    body = {"tools": [{"type": "web_search"}], "vendor": {"credentials": "configured"}}
    alias = {
        "protocol": "openai",
        "api_endpoint": "responses",
        "search": {"model": "m", "extra_body": body},
    }
    data = {
        "llm_providers": {"ignored": {"protocol": "unused"}, "main": alias},
        "fetch_llm": {"providers": [{"provider": "main", "model": "fetch"}]},
    }
    original = copy.deepcopy(data)
    (item,) = config._llm_search_invocations(data)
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
        resolve_config(data, ProviderRegistry(), _environment())
    assert f"search_{kind}.providers" in str(caught.value)
    assert f"{kind}_providers.<alias>.search" in str(caught.value)
    assert "private-model" not in str(caught.value)


@pytest.mark.parametrize("kind", ["llm", "agent"])
def test_duplicate_search_table_is_a_parse_error(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text(f'[{kind}_providers.main.search]\nmodel = "private-model"\n' * 2)
    with pytest.raises(ConfigFailure, match="failed to load config") as caught:
        config.load_toml(path)
    assert "private-model" not in str(caught.value)
    assert "removed" not in str(caught.value)


def _config(*, search: bool = True) -> dict[str, object]:
    aliases: dict[str, dict[str, object]] = {
        "primary": {
            "protocol": "openai",
            "api_endpoint": "chat_completions",
            "credentials": [
                {"api_url": "https://primary.example.test", "api_key_env": "LLM_A_ENV"}
            ],
        },
        "secondary": {
            "protocol": "openai",
            "api_endpoint": "chat_completions",
            "credentials": [
                {
                    "api_url": "https://secondary.example.test",
                    "api_key_env": "LLM_B_ENV",
                    "max_concurrency": 4,
                }
            ],
        },
    }
    if search:
        aliases["primary"]["search"] = {"model": "search-one", "extra_body": {"entry": {"id": 1}}}
        aliases["secondary"]["search"] = {
            "model": "global-model",
            "extra_body": {"scope": {"name": "global"}},
        }
    return {
        "llm_providers": aliases,
        "fetch_llm": {
            "providers": [
                {
                    "provider": "secondary",
                    "model": "fetch-model",
                    "extra_body": {"scope": {"name": "fetch"}},
                }
            ],
            "judge": {
                "providers": [
                    {
                        "provider": "secondary",
                        "model": "judge-model",
                        "extra_body": {"scope": {"name": "judge"}},
                    }
                ]
            },
            "safety": {},
            "content_clean": {
                "providers": [
                    {
                        "provider": "primary",
                        "model": "fetch-model",
                        "extra_body": {"scope": {"name": "fetch"}},
                    }
                ]
            },
            "focus_summary": {},
        },
    }


def _environment() -> dict[str, str]:
    return {"LLM_A_ENV": "x", "LLM_B_ENV": "y"}


_STAGES = ("judge", "safety", "content_clean", "focus_summary")


def _native_config(protocol: str, endpoint: str, options: dict[str, object]) -> dict[str, object]:
    data = _config(search=False)
    alias = _primary(data)
    alias.update(
        protocol=protocol, api_endpoint=endpoint, use_proxy=False, credential_strategy="fill_first"
    )
    credentials = alias["credentials"]
    assert isinstance(credentials, list)
    credentials[0].update(
        api_url="https://proxy.example.test/v1", max_concurrency=3, min_interval_seconds=0.25
    )
    entry = {"provider": "primary", "model": "arbitrary-model", "extra_body": options}
    alias["search"] = {"model": "arbitrary-model", "extra_body": options}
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
    aliases = data["llm_providers"]
    assert isinstance(aliases, dict)
    aliases["secondary"].update(protocol="anthropic", api_endpoint="messages")
    resolved = resolve_llm_config(data, {"LLM_A_ENV": "test-identity"})
    (provider,) = resolved.providers
    assert (provider.protocol, provider.api_endpoint) == (protocol, endpoint)
    assert provider.use_proxy is False
    assert provider.credential_strategy == "fill_first"
    (credential,) = provider.credentials
    assert credential.api_key_env == "LLM_A_ENV"
    assert credential.api_key is not None
    assert credential.options["api_url"] == "https://proxy.example.test/v1"
    assert credential.max_concurrency == 3
    assert credential.rate_policy.min_interval_seconds == 0.25
    (first,) = resolved.search_invocations
    assert (first.provider, first.model, first.extra_body) == (
        "primary",
        "arbitrary-model",
        options,
    )
    assert first.extra_body is not resolved.public_pool.invocations[0].extra_body
    assert resolved.public_pool.invocations == (first,)
    assert resolved.public_pool.provider_strategy == "fill_first"
    for stage in _STAGES:
        assert getattr(resolved, stage).invocations == (first,)


def _assert_native_option_error(
    protocol: str, endpoint: str, options: dict[str, object], field: str
) -> None:
    data = _native_config(protocol, endpoint, options)
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"llm_providers.primary.search.extra_body.{field}" in str(caught.value)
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
def test_native_options_validate_original_pool_positions(scope: str) -> None:
    data = _native_config("openai", "responses", {})
    fetch = data["fetch_llm"]
    assert isinstance(fetch, dict)
    table = fetch if scope == "fetch_llm" else fetch[scope.split(".")[1]]
    assert isinstance(table, dict)
    invalid = {"provider": "primary", "model": "shadowed", "extra_body": {"input": "private-value"}}
    if scope == "fetch_llm":
        for stage in _STAGES:
            fetch[stage]["providers"].append({**invalid, "extra_body": {}})
    index = len(table["providers"])
    table["providers"].append(invalid)
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"{scope}.providers[{index}].extra_body.input" in str(caught.value)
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
            resolved = resolve_llm_config(
                _native_config(protocol, endpoint, options), _environment()
            )
            assert resolved.search_invocations[0].extra_body[field] is False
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
    table["providers"][0] = {"provider": "primary", "model": "missing-budget"}
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    assert f"{scope}.providers[0].extra_body.max_tokens" in str(caught.value)


def test_unknown_native_invocation_reports_path_without_alias_value() -> None:
    data = _native_config("openai", "responses", {})
    fetch = data["fetch_llm"]
    assert isinstance(fetch, dict)
    fetch["providers"].append({"provider": "private-alias-value", "model": "private-model"})
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "fetch_llm.providers[1].provider" in str(caught.value)
    assert "private-alias-value" not in str(caught.value)
    assert "private-model" not in str(caught.value)


@pytest.mark.parametrize("key", ["protocol", "api_endpoint"])
@pytest.mark.parametrize("fields", [{}, {"value": None}, {"value": ""}, {"value": 3}])
def test_native_pair_requires_both_nonempty_strings(key: str, fields: dict[str, object]) -> None:
    data = _native_config("openai", "responses", {})
    primary = _primary(data)
    primary.pop(key)
    if fields:
        primary[key] = fields["value"]
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"llm_providers.primary.{key}" in str(caught.value)


@pytest.mark.parametrize("public", [{}, {"providers": []}])
def test_stage_pools_can_supply_all_four_models_without_public_entries(
    public: dict[str, object],
) -> None:
    data = {
        "llm_providers": _config(search=False)["llm_providers"],
        "fetch_llm": {
            **public,
            **{
                stage: {"providers": [{"provider": "secondary", "model": stage}]}
                for stage in _STAGES
            },
        },
    }
    resolved = resolve_llm_config(data, _environment())
    assert not resolved.public_pool.invocations
    assert resolved.search_invocations == ()
    assert [provider.name for provider in resolved.providers] == ["secondary"]
    for stage in _STAGES:
        (member,) = getattr(resolved, stage).invocations
        assert (member.provider, member.model, member.extra_body) == ("secondary", stage, {})


def test_fetch_strategies_belong_to_their_own_pools() -> None:
    data = {
        "llm_providers": _config()["llm_providers"],
        "fetch_llm": {
            "providers": [{"provider": "primary", "model": "m"}],
            "provider_strategy": "fill_first",
            "safety": {"provider_strategy": "round_robin"},
            "content_clean": {"provider_strategy": "fill_first"},
        },
    }
    resolved = resolve_llm_config(data, _environment())
    assert resolved.public_pool.provider_strategy == "fill_first"
    assert resolved.judge.provider_strategy == resolved.safety.provider_strategy == "round_robin"
    assert resolved.content_clean.provider_strategy == "fill_first"


@pytest.mark.parametrize("missing", [None, *_STAGES])
def test_every_fetch_stage_needs_effective_candidates(missing: str | None) -> None:
    data = {
        "llm_providers": _config()["llm_providers"],
        "fetch_llm": {
            stage: {"providers": [{"provider": "primary", "model": stage}]}
            for stage in _STAGES
            if missing is not None and stage != missing
        },
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"fetch_llm.{missing or 'judge'}" in str(caught.value)
    assert "providers" in str(caught.value)


@pytest.mark.parametrize("stage", [None, *_STAGES])
def test_same_fetch_pool_rejects_duplicate_identity_despite_different_body(
    stage: str | None,
) -> None:
    member = {"provider": "primary", "model": "m"}
    duplicates = {"providers": [member, {**member, "extra_body": {"private": "payload-marker"}}]}
    fetch = duplicates if stage is None else {"providers": [member], stage: duplicates}
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(
            {"llm_providers": _config()["llm_providers"], "fetch_llm": fetch}, _environment()
        )
    path = "fetch_llm" if stage is None else f"fetch_llm.{stage}"
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"{path}.providers[1]" in str(caught.value)
    assert "duplicate" in str(caught.value)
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
            ([{"model": "m", **fields}], "[0].provider")
            for fields in (
                {},
                {"provider": ""},
                {"provider": " "},
                {"provider": True},
            )
        ],
        *[
            ([{"provider": "primary", **fields}], "[0].model")
            for fields in (
                {},
                {"model": ""},
                {"model": " "},
                {"model": 2},
            )
        ],
        *[
            ([{"provider": "primary", "model": "m", "extra_body": value}], "[0].extra_body")
            for value in (None, ["bad"], "private-marker", False)
        ],
    ],
)
def test_invalid_invocation_reports_field_without_values(
    scope: str, entries: object, suffix: str
) -> None:
    table = {"providers": entries}
    fetch: dict[str, object] = {"providers": [{"provider": "primary", "model": "m"}]}
    data = {"llm_providers": _config()["llm_providers"], "fetch_llm": fetch}
    if scope == "fetch_llm.judge":
        fetch["judge"] = table
    else:
        data[scope] = table
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"{scope}.providers{suffix}" in str(caught.value)
    assert "private-marker" not in str(caught.value)


@pytest.mark.parametrize(
    "legacy", [{}, None, {"default_max_concurrency": 2}, {"extra_body": "private-marker"}]
)
def test_global_default_presence_requires_explicit_migration(legacy: object) -> None:
    data = {
        "global_default_llm": legacy,
        "fetch_llm": {"providers": [{"provider": "primary", "model": "m"}]},
    }
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert "global_default_llm" in str(caught.value)
    assert "llm_providers.<alias>.search" in str(caught.value)
    assert "README.md#fetch-llm-configuration-migration" in str(caught.value)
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
        legacy["providers"] = [{"provider": "primary", "model": "m"}]
    data = {
        "fetch_llm": legacy if stage is None else {stage: legacy},
    }
    path = "fetch_llm" if stage is None else f"fetch_llm.{stage}"
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"{path}.{key}" in str(caught.value)
    assert f"{path}.providers" in str(caught.value)
    assert "README.md#fetch-llm-configuration-migration" in str(caught.value)
    assert "marker-value" not in str(caught.value)


def test_invocation_identity_and_extra_body_are_scoped_to_each_pool() -> None:
    nested = ["public"]
    entry = {"provider": "primary", "model": "m", "extra_body": {"nested": nested}}
    stage_entry = {**entry, "extra_body": {"nested": ["stage"]}}
    aliases = _config()["llm_providers"]
    assert isinstance(aliases, dict)
    aliases["primary"]["search"] = {"model": "m", "extra_body": entry["extra_body"]}
    aliases["secondary"]["search"] = {"model": "m", "extra_body": stage_entry["extra_body"]}
    aliases["Primary"] = aliases["primary"]
    data = {
        "llm_providers": aliases,
        "fetch_llm": {
            "providers": [
                entry,
                {"provider": "primary", "model": "M"},
                {"provider": "Primary", "model": "m"},
            ],
            "judge": {"providers": [stage_entry]},
            "safety": {"providers": []},
        },
    }
    original = copy.deepcopy(data)
    resolved = resolve_llm_config(data, _environment())
    assert data == original
    assert [(item.provider, item.model) for item in resolved.public_pool.invocations] == [
        ("primary", "m"),
        ("primary", "M"),
        ("Primary", "m"),
    ]
    assert resolved.safety.invocations == resolved.focus_summary.invocations == ()
    assert resolved.public_pool.provider_strategy == "round_robin"
    assert resolved.judge.invocations[0].extra_body == {"nested": ["stage"]}
    assert resolved.public_pool.invocations[1].extra_body == {}
    assert [item.extra_body for item in resolved.search_invocations] == [
        {"nested": ["public"]},
        {"nested": ["stage"]},
        {"nested": ["public"]},
    ]
    nested.append("changed")
    assert resolved.public_pool.invocations[0].extra_body == {"nested": ["public"]}
    assert resolved.search_invocations[0].extra_body == {"nested": ["public"]}
    assert (
        resolved.search_invocations[0].extra_body["nested"]
        is not resolved.search_invocations[2].extra_body["nested"]
    )


@pytest.mark.parametrize("stage", [None, *_STAGES])
@pytest.mark.parametrize("value", [None, True, 1, [], {}, "", "private-marker"])
def test_invalid_fetch_strategy_reports_its_pool(stage: str | None, value: object) -> None:
    fetch: dict[str, object] = {"providers": [{"provider": "primary", "model": "m"}]}
    if stage is None:
        fetch["provider_strategy"] = value
    else:
        fetch[stage] = {"provider_strategy": value}
    data = {"llm_providers": _config()["llm_providers"], "fetch_llm": fetch}
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    path = "fetch_llm" if stage is None else f"fetch_llm.{stage}"
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert f"{path}.provider_strategy" in str(caught.value)
    assert "private-marker" not in str(caught.value)


@pytest.mark.parametrize("stage", [None, *_STAGES])
def test_fetch_only_alias_resolves_and_validates_every_credential(stage: str | None) -> None:
    aliases = _config(search=False)["llm_providers"]
    assert isinstance(aliases, dict)
    aliases["secondary"]["credentials"].append(
        {"api_url": "https://backup.example.test", "api_key_env": "BACKUP_ENV"}
    )
    only = {"providers": [{"provider": "secondary", "model": "m"}]}
    fetch = (
        only
        if stage is None
        else {
            "providers": [{"provider": "primary", "model": "m"}],
            stage: only,
        }
    )
    data = {"llm_providers": aliases, "fetch_llm": fetch}
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    assert caught.value.code == ErrorCode.CONFIG_ERROR
    assert "llm_providers.secondary.credentials[1].api_key_env" in str(caught.value)
    resolved = resolve_llm_config(data, {**_environment(), "BACKUP_ENV": "synthetic"})
    (provider,) = [item for item in resolved.providers if item.name == "secondary"]
    assert [item.api_key_env for item in provider.credentials] == ["LLM_B_ENV", "BACKUP_ENV"]


def test_resolve_llm_config_accepts_public_pool_and_explicit_search() -> None:
    data = _config(search=False)
    _primary(data)["search"] = {"model": "m-search"}
    data["fetch_llm"] = {
        "providers": [
            {"provider": "secondary", "model": "m-b"},
            {"provider": "primary", "model": "m-a"},
        ]
    }
    resolved = resolve_llm_config(data, _environment())

    assert [(item.provider, item.model) for item in resolved.public_pool.invocations] == [
        ("secondary", "m-b"),
        ("primary", "m-a"),
    ]
    assert [(item.provider, item.model) for item in resolved.search_invocations] == [
        ("primary", "m-search")
    ]
    assert {provider.name for provider in resolved.providers} == {"primary", "secondary"}
    with pytest.raises(FrozenInstanceError):
        resolved.public_pool.invocations = ()  # type: ignore[misc]


def test_resolve_llm_config_preserves_independent_search_and_fetch_invocations() -> None:
    data = _config()
    original = copy.deepcopy(data)
    resolved = resolve_llm_config(data, _environment())

    assert [
        (provider.name, provider.credentials[0].max_concurrency) for provider in resolved.providers
    ] == [("primary", None), ("secondary", 4)]
    assert [invocation.provider for invocation in resolved.search_invocations] == [
        "primary",
        "secondary",
    ]
    assert [invocation.model for invocation in resolved.search_invocations] == [
        "search-one",
        "global-model",
    ]
    assert resolved.search_invocations[0].extra_body == {"entry": {"id": 1}}
    assert resolved.search_invocations[1].extra_body == {"scope": {"name": "global"}}

    (judge,) = resolved.judge.invocations
    (common,) = resolved.public_pool.invocations
    (clean,) = resolved.content_clean.invocations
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
    assert resolved.safety.invocations == resolved.focus_summary.invocations == ()
    assert data == original
    aliases = data["llm_providers"]
    assert isinstance(aliases, dict)
    aliases["secondary"]["search"]["extra_body"]["scope"]["name"] = "mutated"
    assert resolved.search_invocations[1].extra_body == {"scope": {"name": "global"}}
    assert resolved.search_invocations[1].extra_body is not common.extra_body


def test_referenced_llm_alias_resolves_ordered_credentials() -> None:
    data = {
        "llm_providers": {
            "primary": {
                "protocol": "openai",
                "api_endpoint": "chat_completions",
                "search": {"model": "search-model"},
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
        "fetch_llm": {"providers": [{"provider": "primary", "model": "global-model"}]},
    }
    original = copy.deepcopy(data)
    resolved = resolve_llm_config(data, _environment())
    assert len(resolved.providers) == 1
    provider = resolved.providers[0]
    assert (provider.name, provider.protocol, provider.api_endpoint) == (
        "primary",
        "openai",
        "chat_completions",
    )
    first, second = provider.credentials
    assert [member.options["api_url"] for member in provider.credentials] == [
        "https://first.example.test",
        "https://second.example.test",
    ]
    assert [member.api_key_env for member in provider.credentials] == ["LLM_A_ENV", "LLM_B_ENV"]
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
    assert resolved.search_invocations[0].model == "search-model"
    assert resolved.public_pool.invocations[0].provider == provider.name
    assert resolved.public_pool.invocations[0].model == "global-model"
    assert data == original


def _primary(data: dict[str, object]) -> dict[str, object]:
    tables = data["llm_providers"]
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
    assert resolve_llm_config(data, _environment()).providers[0].credential_strategy == expected


@pytest.mark.parametrize("key", ["credentials_strategy", "max_concurency"])
def test_referenced_llm_alias_rejects_unknown_options(key: str) -> None:
    data = _config()
    _primary(data)[key] = "fill_first"

    with pytest.raises(ConfigFailure, match=r"llm_providers.primary.*unknown") as caught:
        resolve_llm_config(data, _environment())

    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "fill_first" not in str(caught.value)


@pytest.mark.parametrize("value", ["fill_out", "unknown", "", None, True, 1, [], {}])
def test_llm_credential_strategy_rejects_invalid_values(value: object) -> None:
    data = _config()
    _primary(data)["credential_strategy"] = value
    with pytest.raises(ConfigFailure, match=r"llm_providers.primary.credential_strategy"):
        resolve_llm_config(data, _environment())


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
    table = _primary(data) if referenced else {}
    if not referenced:
        tables = data["llm_providers"]
        assert isinstance(tables, dict)
        tables["unused"] = table
    if not mixed:
        table.pop("credentials", None)
    table[key] = "[REDACTED_SECRET]"
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    alias = "primary" if referenced else "unused"
    assert f"llm_providers.{alias}.{key}" in str(caught.value)
    assert "removed" in str(caught.value)
    assert "[REDACTED_SECRET]" not in str(caught.value)


def test_llm_legacy_category_default_is_rejected() -> None:
    data = _config()
    tables = data["llm_providers"]
    assert isinstance(tables, dict)
    tables["default_max_concurrency"] = 2
    with pytest.raises(ConfigFailure, match=r"llm_providers.default_max_concurrency.*removed"):
        resolve_llm_config(data, _environment())


@pytest.mark.parametrize("value", [None, [], {}, "bad", True, [None], [{}]])
def test_referenced_llm_credentials_require_nonempty_tables(value: object) -> None:
    data = _config()
    _primary(data)["credentials"] = value
    with pytest.raises(ConfigFailure, match=r"llm_providers.primary.credentials"):
        resolve_llm_config(data, _environment())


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
    with pytest.raises(ConfigFailure, match=r"llm_providers.primary.credentials\[0\]") as caught:
        resolve_llm_config(data, _environment())
    if key == "default_max_concurrency":
        assert "removed" in str(caught.value)


@pytest.mark.parametrize(
    "path",
    [
        ("llm_providers", "primary", "search"),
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
        resolve_llm_config(data, _environment())
    assert "default_max_concurrency" in str(caught.value)
    assert "removed" in str(caught.value)


def test_llm_extra_body_and_unused_fields_keep_their_existing_boundary() -> None:
    data = _config()
    aliases = data["llm_providers"]
    fetch = data["fetch_llm"]
    assert isinstance(aliases, dict) and isinstance(fetch, dict)
    vendor_body = {"default_max_concurrency": 3, "credentials": "vendor-payload"}
    aliases["secondary"]["search"]["extra_body"] = vendor_body
    fetch["judge"]["providers"][0]["extra_body"] = vendor_body
    tables = data["llm_providers"]
    assert isinstance(tables, dict)
    tables["unused"] = {
        "protocol": None,
        "credentials": [{"api_key_env": "MISSING_ENV"}],
        "credential_strategy": "invalid",
        "use_proxy": None,
        "unknown": True,
    }
    resolved = resolve_llm_config(data, _environment())
    assert resolved.search_invocations[1].extra_body == vendor_body
    assert resolved.judge.invocations[0].extra_body == vendor_body
    assert [provider.name for provider in resolved.providers] == ["primary", "secondary"]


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
        resolve_llm_config(data, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"llm_providers.primary.credentials[1].{field}" in str(caught.value)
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
    resolved = resolve_llm_config(data, _environment()).providers[0].credentials[0]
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
        resolve_llm_config(data, _environment())
    assert f"llm_providers.primary.credentials[0].{key}" in str(caught.value)


def test_referenced_llm_validates_each_credential_environment() -> None:
    data = _config()
    members = _primary(data)["credentials"]
    assert isinstance(members, list)
    members.append({"api_url": "https://second.example.test", "api_key_env": "MISSING_ENV"})
    with pytest.raises(ConfigFailure, match=r"llm_providers.primary.credentials\[1\].api_key_env"):
        resolve_llm_config(data, _environment())


Mutator = Callable[[dict[str, object]], None]


def _missing_provider(data: dict[str, object]) -> None:
    fetch = data["fetch_llm"]
    assert isinstance(fetch, dict)
    providers = fetch["providers"]
    assert isinstance(providers, list)
    providers.append({"provider": "missing", "model": "unknown-model"})


def _bad_protocol(data: dict[str, object]) -> None:
    providers = data["llm_providers"]
    assert isinstance(providers, dict)
    primary = providers["primary"]
    assert isinstance(primary, dict)
    primary["protocol"] = "anthropic"


def _bad_endpoint(data: dict[str, object]) -> None:
    providers = data["llm_providers"]
    assert isinstance(providers, dict)
    primary = providers["primary"]
    assert isinstance(primary, dict)
    primary["api_endpoint"] = "messages"


def _bad_concurrency(data: dict[str, object]) -> None:
    providers = data["llm_providers"]
    assert isinstance(providers, dict)
    primary = providers["primary"]
    assert isinstance(primary, dict)
    credentials = primary["credentials"]
    assert isinstance(credentials, list)
    credentials[0]["max_concurrency"] = 0


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (_missing_provider, "unknown referenced LLM provider"),
        (_bad_protocol, "unsupported LLM provider protocol/endpoint"),
        (_bad_endpoint, "unsupported LLM provider protocol/endpoint"),
        (_bad_concurrency, "llm_providers.primary.credentials[0].max_concurrency"),
    ],
)
def test_resolve_llm_config_rejects_invalid_referenced_provider(
    mutate: Mutator, message: str
) -> None:
    data = _config()
    mutate(data)
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert message in str(caught.value)


def test_resolve_llm_config_allows_absent_search_tables() -> None:
    data = _config(search=False)
    resolved = resolve_llm_config(data, _environment())
    assert resolved.search_invocations == ()


@pytest.mark.parametrize(
    "value",
    [None, False, 1, "synthetic_input_limit_sentinel", [], {"unknown": 1024}],
)
def test_input_limits_reject_non_tables_and_unknown_keys(value: object) -> None:
    data = _config()
    data["input_limits"] = value

    with pytest.raises(ConfigFailure, match="input_limits") as caught:
        resolve_config(data, ProviderRegistry(), _environment())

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
        resolve_config(data, ProviderRegistry(), _environment())

    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert "synthetic_input_limit_sentinel" not in str(caught.value)


def test_input_limits_default_to_128_kib_llm_and_96_kib_agent() -> None:
    resolved = resolve_config(_config(), ProviderRegistry(), _environment())

    assert hasattr(resolved, "input_limits"), "resolve_config must expose input byte budgets"
    assert resolved.input_limits.llm_request_body_bytes == 131072
    assert resolved.input_limits.agent_prompt_bytes == 98304


@pytest.mark.parametrize("limits", [{}, {"llm_request_body_bytes": 2048}])
def test_input_limits_preserve_legacy_resolved_config_construction(
    limits: dict[str, object],
) -> None:
    data = _config()
    data["input_limits"] = limits
    resolved = resolve_config(data, ProviderRegistry(), _environment())

    legacy = type(resolved)(resolved.web, resolved.llm, resolved.retry)

    assert legacy.input_limits.llm_request_body_bytes == 131072
    assert legacy.input_limits.agent_prompt_bytes == 98304
    for key in ("llm_request_body_bytes", "agent_prompt_bytes"):
        with pytest.raises(FrozenInstanceError):
            setattr(legacy.input_limits, key, 1)


def test_input_limits_customize_llm_budget_without_changing_agent_default() -> None:
    data = _config()
    data["input_limits"] = {"llm_request_body_bytes": 2048}
    original = copy.deepcopy(data)

    resolved = resolve_config(data, ProviderRegistry(), _environment())

    assert resolved.input_limits.llm_request_body_bytes == 2048
    assert resolved.input_limits.agent_prompt_bytes == 98304
    assert resolved.llm.search_invocations[0].extra_body == {"entry": {"id": 1}}
    assert resolved.llm.judge.invocations[0].extra_body == {"scope": {"name": "judge"}}
    assert data == original


@pytest.mark.parametrize(
    ("proxy_fields", "expected"),
    [({}, True), ({"use_proxy": True}, True), ({"use_proxy": False}, False)],
)
def test_llm_provider_use_proxy_defaults_and_boolean_values(
    proxy_fields: dict[str, object], expected: bool
) -> None:
    data = _config()
    tables = data["llm_providers"]
    assert isinstance(tables, dict)
    for name in ("primary", "secondary"):
        table = tables[name]
        assert isinstance(table, dict)
        table.update(proxy_fields)
    resolved = resolve_llm_config(data, _environment())
    assert [provider.use_proxy for provider in resolved.providers] == [expected, expected]
    invocations = (
        *resolved.search_invocations,
        *resolved.public_pool.invocations,
        *resolved.judge.invocations,
        *resolved.safety.invocations,
        *resolved.content_clean.invocations,
        *resolved.focus_summary.invocations,
    )
    assert all("use_proxy" not in invocation.extra_body for invocation in invocations)
    assert resolved.search_invocations[0].extra_body == {"entry": {"id": 1}}
    assert resolved.judge.invocations[0].extra_body == {"scope": {"name": "judge"}}


@pytest.mark.parametrize("name", ["primary", "secondary"])
@pytest.mark.parametrize("value", ["false", "do-not-echo-proxy", 0, 1, None, [], {}, ()])
def test_llm_provider_use_proxy_is_strict_boolean(name: str, value: object) -> None:
    data = _config()
    tables = data["llm_providers"]
    assert isinstance(tables, dict)
    table = tables[name]
    assert isinstance(table, dict)
    table["use_proxy"] = value
    with pytest.raises(ConfigFailure) as caught:
        resolve_llm_config(data, _environment())
    assert caught.value.code is ErrorCode.CONFIG_ERROR
    assert f"llm_providers.{name}.use_proxy" in str(caught.value)
    assert "do-not-echo-proxy" not in str(caught.value)


@pytest.mark.parametrize("value", ["false", 0, 1, None, [], {}])
def test_unreferenced_llm_provider_use_proxy_remains_ignored(value: object) -> None:
    data = _config()
    tables = data["llm_providers"]
    assert isinstance(tables, dict)
    tables["unused"] = {"use_proxy": value}
    resolved = resolve_llm_config(data, _environment())
    assert [provider.name for provider in resolved.providers] == ["primary", "secondary"]


def test_llm_provider_use_proxy_and_credentials_are_frozen() -> None:
    from agent_search_gateway.config import LLMProviderConfig, ResolvedCredential
    from agent_search_gateway.observability import SecretValue

    credential = ResolvedCredential(
        options={"api_url": "https://provider.example.test"},
        api_key=SecretValue("[REDACTED_SECRET]"),
        max_concurrency=7,
    )
    provider = LLMProviderConfig("primary", "openai", "chat_completions", (credential,))
    assert provider.credentials == (credential,)
    assert provider.credentials[0].max_concurrency == 7
    assert provider.use_proxy is True
    assert provider.credential_strategy == "round_robin"
    assert "https://provider.example.test" not in repr(provider)
    with pytest.raises(FrozenInstanceError):
        provider.use_proxy = False  # type: ignore[misc]
    with pytest.raises(TypeError):
        provider.credentials[0].options["api_url"] = "https://changed.example.test"  # type: ignore[index]
